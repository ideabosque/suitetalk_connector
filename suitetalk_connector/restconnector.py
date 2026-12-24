#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
RESTConnector: Replaces all SOAP methods in the original SOAPConnector with NetSuite REST API calls.
Implemented based on the NetSuite REST API Browser (Record API v1, 2026.1) documentation.

Core mappings:
  - SOAP search()        → REST GET  /record/v1/{recordType}?q={NSQL}&limit=&offset=
  - SOAP add()           → REST POST /record/v1/{recordType}
  - SOAP update()        → REST PATCH /record/v1/{recordType}/{id}
  - SOAP upsert()        → REST PUT  /record/v1/{recordType}/{id} or /eid:{externalId}
  - SOAP get()           → REST GET  /record/v1/{recordType}/{id}?expandSubResources=true
  - SOAP asyncSearch()   → REST POST /query/v1/suiteql + Prefer: respond-async
                           (the jobId of a 202 response is taken from the Location header .../async/v1/job/<id>)
  - SOAP getAsyncResult()→ REST POST /async/query/v1/suiteql?page=N (replays the cached original query)
  - SOAP getSelectValue  → REST metadata catalog / SuiteQL
  - SOAP getDeleted      → REST SuiteQL query on DeletedRecord (scriptid filter + recordid column)
  - zeep RecordRef       → JSON {"id": "X"}
  - zeep CustomFieldList → used directly as keys of the JSON dict
  - zeep Search*Field    → NSQL query string
"""
from __future__ import print_function

__author__ = "bibow"

import asyncio
import concurrent.futures
import json
import math
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta
from decimal import Decimal
from functools import reduce

import requests
import warlock
from pytz import timezone
from requests_oauthlib import OAuth1
from tenacity import retry, stop_after_attempt, wait_exponential

datetime_format = "%m/%d/%Y %H:%M:%S"
datetime_format_regex = re.compile(r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}:\d{2}$")
rest_datetime_format = "%Y-%m-%dT%H:%M:%S%z"


class RESTConnector(object):
    """A connector replacing SOAP with the NetSuite REST API, keeping method signatures compatible with SOAPConnector."""

    # Set used in REST to determine Transaction-type records (replaces the original SOAP search_data_type check)
    TRANSACTION_RECORD_TYPES = {
        "salesOrder",
        "estimate",
        "opportunity",
        "returnAuthorization",
        "invoice",
        "purchaseOrder",
        "itemReceipt",
        "itemFulfillment",
        "binTransfer",
        "vendorBill",
        "customerDeposit",
        "cashSale",
        "inventoryTransfer",
        "inventoryAdjustment",
        "journalEntry",
    }

    # In SuiteQL, item subtypes are unified into the item table (replaces the original item_data_type zeep type mapping)
    ITEM_RECORD_TYPES = {
        "inventoryItem",
        "lotNumberedInventoryItem",
        "nonInventoryResaleItem",
    }

    # SuiteQL item-table filter per REST item record type. The item table has
    # no `type` column in SuiteQL (verified 2026-12-10: SELECT type fails);
    # subtypes are expressed by itemtype + islotitem instead
    # (verified: DISTINCT itemtype = InvtPart / NonInvtPart / ...).
    ITEM_RECORD_TYPE_SUITEQL_FILTERS = {
        "inventoryItem": "itemtype = 'InvtPart' AND islotitem = 'F'",
        "lotNumberedInventoryItem": "itemtype = 'InvtPart' AND islotitem = 'T'",
        "nonInventoryItem": "itemtype = 'NonInvtPart'",
        "nonInventoryResaleItem": "itemtype = 'NonInvtPart'",
    }

    # In-process search context cache limit (search_id → search context; job_id → async query SQL)
    _SEARCH_CACHE_SIZE = 64

    def __init__(self, logger, **setting):
        self.logger = logger
        self.setting = setting
        self.transaction_update_restrict_attributes = setting["NETSUITEMAPPINGS"][
            "transaction_update_restrict_attributes"
        ]
        self.person_update_restrict_attributes = setting["NETSUITEMAPPINGS"][
            "person_update_restrict_attributes"
        ]
        self.lookup_select_values = setting["NETSUITEMAPPINGS"]["lookup_select_values"]
        self.lookup_record_fields = setting["NETSUITEMAPPINGS"]["lookup_record_fields"]
        self.lookup_join_fields = setting["NETSUITEMAPPINGS"]["lookup_join_fields"]
        self.custom_records = setting["NETSUITEMAPPINGS"]["custom_records"]
        self.item_detail_record_types = setting["NETSUITEMAPPINGS"][
            "item_detail_record_types"
        ]
        self.inventory_detail_record_types = setting["NETSUITEMAPPINGS"][
            "inventory_detail_record_types"
        ]
        self.transaction_update_statuses = setting["NETSUITEMAPPINGS"].get(
            "transaction_update_statuses", {}
        )
        self.max_workers = int(setting.get("MAX_WORKERS", 2))
        self.num_async_tasks = int(setting.get("NUM_ASYNC_TASKS", 10))

        # REST service URL
        company_url = (
            f"https://{self.setting['ACCOUNT'].lower().replace('_', '-')}"
            ".suitetalk.api.netsuite.com"
        )
        self.rest_services = f"{company_url}/services/rest"
        self._models = {}
        # Reverse-lookup cache for live select values: {(record_type, field, sublist): {refName: id}}
        self._select_values_cache = {}
        # REST has no server-side searchId: search_id → search context cache, used to continue paginated queries (original conditions preserved)
        self._search_cache = OrderedDict()
        # jobId → original async SuiteQL SQL, replayed by get_async_result
        self._async_search_cache = OrderedDict()

    @staticmethod
    def _trim_cache(cache, size=_SEARCH_CACHE_SIZE):
        while len(cache) > size:
            cache.popitem(last=False)

    def _cache_search_context(self, context):
        """Register the search context and return the generated search_id."""
        search_id = uuid.uuid4().hex
        self._search_cache[search_id] = context
        self._trim_cache(self._search_cache)
        return search_id

    def _continue_search(self, search_id, page_index, limit):
        """
        Continue fetching the specified page using the cached search context —
        replaces SOAP searchMoreWithId pagination.
        REST has no server-side searchId; pagination is implemented by replaying
        the original conditions + offset.
        """
        ctx = self._search_cache.get(str(search_id))
        if ctx is None:
            raise Exception(
                f"Unknown search_id ({search_id}); the search must be executed "
                "in the current session before pagination."
            )
        offset = (int(page_index) - 1) * limit
        if ctx.get("saved_search_id"):
            return self._saved_search_request(
                ctx["saved_search_id"],
                condition=ctx.get("condition"),
                limit=limit,
                offset=offset,
            )
        return self.search(
            ctx["record_type"],
            condition=ctx.get("condition"),
            limit=limit,
            offset=offset,
        )

    # ======================== Authentication ========================

    @property
    def auth(self):
        """OAuth 1.0 authentication, consistent with RESTConnector."""
        return OAuth1(
            self.setting["CONSUMER_KEY"],
            self.setting["CONSUMER_SECRET"],
            self.setting["TOKEN_ID"],
            self.setting["TOKEN_SECRET"],
            realm=self.setting["ACCOUNT"],
            signature_method="HMAC-SHA256",
        )

    # ======================== Decorators and async utilities ========================

    def search_result_decorator():
        """Search result logging decorator, consistent with SOAPConnector."""

        def decorator(func):
            def wrapper(self, *args, **kwargs):
                result = func(self, *args, **kwargs)

                if result.get("job_id"):
                    self.logger.info(
                        f"Job ID {result['job_id']}: status ({result['status']}) "
                        f"at percent completed ({result['percent_completed']}) "
                        f"with estimated time to complete ({result['est_remaining_duration']})."
                    )
                    return result

                self.logger.info(
                    f"Total_records/Total_pages {result['total_records']}/{result['total_pages']}: "
                    f"{len(result['records'])} records at page {result['page_index']}."
                )
                return result

            return wrapper

        return decorator

    async def async_worker(self, funct, entities, **kwargs):
        return funct(entities, **kwargs)

    def dispatch_async_worker(self, funct, entities, **kwargs):
        """Dispatch async tasks concurrently, consistent with SOAPConnector."""
        tasks = []
        num_segments = self.num_async_tasks

        async def task_wrapper(funct, entities_slice, **kwargs):
            return await self.async_worker(funct, entities_slice, **kwargs)

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=self.max_workers
        ) as executor:
            start_idx = 0
            for i in range(num_segments):
                items_per_segment = (
                    len(entities) // num_segments
                    if (i + 1) > (len(entities) % num_segments)
                    else math.ceil(len(entities) / num_segments)
                )
                end_idx = start_idx + items_per_segment
                tasks.append(
                    executor.submit(
                        asyncio.run,
                        task_wrapper(
                            funct,
                            entities[start_idx:end_idx],
                            **kwargs,
                        ),
                    )
                )
                if end_idx == len(entities):
                    break
                start_idx = end_idx
                if (i + 1) % 10 == 0:
                    time.sleep(10)

        total_tasks = len(tasks)
        completed_tasks = 0
        gathered_results = []
        for task in concurrent.futures.as_completed(tasks):
            result = task.result()
            gathered_results.append(result)
            completed_tasks += 1
            progress_percent = (completed_tasks / total_tasks) * 100
            self.logger.info(f"Progress ({funct.__name__}): {progress_percent:.2f}%")
        return gathered_results

    # ======================== Core REST CRUD methods ========================

    def get_model(self, record_type):
        """Get the warlock data model for request body validation, consistent with RESTConnector."""
        if record_type not in self._models:
            schema = self.get_schema(record_type)
            self._models[record_type] = warlock.model_factory(schema)
        return self._models[record_type]

    def get_schema(self, record_type):
        """Get the JSON Schema of a record type."""
        request_url = (
            f"{self.rest_services}/record/v1/metadata-catalog/{record_type}"
        )
        headers = {"Accept": "application/schema+json"}
        response = requests.get(request_url, auth=self.auth, headers=headers)
        if response.status_code == 200:
            return json.loads(response.text)
        self.logger.error(response.content)
        raise Exception(response.content)

    def _fetch_href(self, href):
        """GET a sub-resource link and return the JSON dict (None on failure)."""
        response = requests.get(
            href, auth=self.auth, headers={"Accept": "application/json"}
        )
        if response.status_code == 200:
            return json.loads(response.text)
        self.logger.warning(f"Expand sub-resource failed ({response.status_code}): {href}")
        return None

    def _expand_subresources(self, obj, depth=5, cache=None):
        """
        Recursively expand sub-resource references in REST v1 responses.
        Verified (2026.1): the expandSubResources query parameter no longer works;
        sublists of the main response (item / inventoryAssignment, etc.) contain
        only {"links": [...]} references, so the href of rel="self" in links must
        be GET level by level to obtain real data:
          main record → item (row collection {"items":[...]}) → row detail
          (item reference with id/refName, inventoryDetail pure reference) →
          inventoryDetail detail → inventoryAssignment collection.
        Pure reference (only a links key) → expand and replace; collection
        response (with an items key) → expand into the items array; reference
        with id/refName → keep as is (avoids extra requests).
        """
        if depth <= 0:
            return obj
        if cache is None:
            cache = {}
        if isinstance(obj, list):
            return [self._expand_subresources(i, depth - 1, cache) for i in obj]
        if not isinstance(obj, dict):
            return obj

        # The pure-reference object itself (only a links key): expand by GETting the href.
        # Row elements in a collection response are often pure references
        # (e.g. itemFulfillment.item.items[*]); if not expanded they would
        # collapse into an empty dict, causing row data loss.
        if obj and set(obj.keys()) == {"links"}:
            href = (obj.get("links") or [{}])[0].get("href")
            if href and href not in cache:
                cache[href] = True
                data = self._fetch_href(href)
                if data is None:
                    return {}
                if isinstance(data, dict) and "items" in data:
                    return [
                        self._expand_subresources(i, depth - 1, cache)
                        for i in data.get("items") or []
                    ]
                return self._expand_subresources(data, depth - 1, cache)
            # href already processed (deduplicated) or missing: return an empty dict to preserve row structure
            return {} if href in cache else obj

        result = {}
        for key, value in obj.items():
            if key == "links":
                continue
            # Pure-reference dict: only a links key → expand by GETting the href
            if (
                isinstance(value, dict)
                and value
                and set(value.keys()) == {"links"}
            ):
                href = (value.get("links") or [{}])[0].get("href")
                if href and href not in cache:
                    cache[href] = True
                    data = self._fetch_href(href)
                    if data is None:
                        result[key] = None
                        continue
                    # Collection response → expand the items array; detail response → expand recursively
                    if isinstance(data, dict) and "items" in data:
                        result[key] = [
                            self._expand_subresources(i, depth - 1, cache)
                            for i in data.get("items") or []
                        ]
                    else:
                        result[key] = self._expand_subresources(
                            data, depth - 1, cache
                        )
                else:
                    result[key] = None if href in cache else value
                continue
            # Other structures: process recursively
            if isinstance(value, dict):
                result[key] = self._expand_subresources(value, depth - 1, cache)
            elif isinstance(value, list):
                result[key] = [
                    self._expand_subresources(i, depth - 1, cache) for i in value
                ]
            else:
                result[key] = value
        return result

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def get(self, record_type, record_id, use_external_id=False, expand_sub_resources=True):
        """REST GET a single record — replaces SOAP get(baseRef=recordRef)."""
        if use_external_id:
            request_url = (
                f"{self.rest_services}/record/v1/{record_type}/eid:{record_id}"
            )
        else:
            request_url = f"{self.rest_services}/record/v1/{record_type}/{record_id}"
        # Note: the expandSubResources query parameter no longer works in 2026.1; sublists are expanded by _expand_subresources
        response = requests.get(request_url, auth=self.auth)
        if response.status_code == 200:
            record = json.loads(response.text)
            if expand_sub_resources:
                return self._expand_subresources(record)
            return record
        if response.status_code == 404:
            return None
        self.logger.error(response.content)
        raise Exception(response.content)

    @staticmethod
    def _normalize_decimals(obj):
        """Recursively convert Decimal values to float, in place.

        Pipeline data (DynamoDB) carries Decimal numbers. Instead of guarding
        every arithmetic site, the connector normalizes the payload once at
        its entry boundaries (insert_update_transaction and
        add/update/upsert): after this pass no Decimal survives, so mixed
        float/Decimal arithmetic cannot recur. Conversion is in place — the
        caller's dict identity and the pop side effects of
        insert_update_transaction are preserved. json.dumps(
        default=_json_default) stays as a final safety net.
        """
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, Decimal):
                    obj[key] = float(value)
                else:
                    RESTConnector._normalize_decimals(value)
        elif isinstance(obj, list):
            for index, value in enumerate(obj):
                if isinstance(value, Decimal):
                    obj[index] = float(value)
                else:
                    RESTConnector._normalize_decimals(value)
        return obj

    @staticmethod
    def _json_default(obj):
        """JSON encoder fallback for write bodies.

        Pipeline data (e.g. DynamoDB) carries Decimal numbers that plain
        json.dumps cannot encode (TypeError: Object of type Decimal is not
        JSON serializable — seen in production on the salesOrder write path,
        2026-12-23). REST accepts plain JSON numbers, so Decimal is emitted
        as float.
        """
        if isinstance(obj, Decimal):
            return float(obj)
        raise TypeError(
            f"Object of type {obj.__class__.__name__} is not JSON serializable"
        )

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def add(self, record_type, record, external_id=None):
        """REST POST to create a record — replaces SOAP add(record)."""
        record = self._normalize_decimals(record)
        request_url = f"{self.rest_services}/record/v1/{record_type}"
        method = "POST"
        if external_id:
            request_url = (
                f"{self.rest_services}/record/v1/{record_type}/eid:{external_id}"
            )
            method = "PUT"
        response = requests.request(
            method,
            request_url,
            auth=self.auth,
            data=json.dumps(record, default=self._json_default),
            headers={"Content-Type": "application/json"},
        )
        if response.status_code in (200, 201, 204):
            if response.text:
                return json.loads(response.text)
            return {"id": external_id} if external_id else True
        self.logger.error(response.content)
        raise Exception(response.content)

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def update(self, record_type, record_id, record, params=None, use_external_id=False):
        """REST PATCH to update a record — replaces SOAP update(record)."""
        record = self._normalize_decimals(record)
        if use_external_id:
            request_url = (
                f"{self.rest_services}/record/v1/{record_type}/eid:{record_id}"
            )
        else:
            request_url = f"{self.rest_services}/record/v1/{record_type}/{record_id}"
        response = requests.request(
            "PATCH",
            request_url,
            auth=self.auth,
            data=json.dumps(record, default=self._json_default),
            params=params or {},
            headers={"Content-Type": "application/json"},
        )
        if response.status_code in (200, 204):
            return True
        self.logger.error(response.content)
        raise Exception(response.content)

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def upsert(self, record_type, record_id, record, use_external_id=False):
        """REST PUT upsert a record — replaces SOAP upsert(record)."""
        record = self._normalize_decimals(record)
        if use_external_id:
            request_url = (
                f"{self.rest_services}/record/v1/{record_type}/eid:{record_id}"
            )
        else:
            request_url = f"{self.rest_services}/record/v1/{record_type}/{record_id}"
        response = requests.request(
            "PUT",
            request_url,
            auth=self.auth,
            data=json.dumps(record, default=self._json_default),
            headers={"Content-Type": "application/json"},
        )
        if response.status_code in (200, 201, 204):
            if response.text:
                return json.loads(response.text)
            return {"id": record_id}
        self.logger.error(response.content)
        raise Exception(response.content)

    def delete(self, record_type, record_id, use_external_id=False):
        """REST DELETE to remove a record — replaces SOAP delete."""
        if use_external_id:
            request_url = (
                f"{self.rest_services}/record/v1/{record_type}/eid:{record_id}"
            )
        else:
            request_url = f"{self.rest_services}/record/v1/{record_type}/{record_id}"
        response = requests.delete(request_url, auth=self.auth)
        if response.status_code in (200, 204):
            return True
        self.logger.error(response.content)
        raise Exception(response.content)

    def _record_type_filter(self, record_type, values):
        """
        Translate a REST record `type` filter into a SuiteQL condition for the
        target table:
        - transaction tables: type → recordtype (all-lowercase values,
          verified 2026-12-10: transaction.recordtype = 'salesorder')
        - item table: type → itemtype + islotitem (the item table has no type
          column; verified 2026-12-10 via DISTINCT itemtype)
        - other tables: pass through unchanged (SuiteQL reports the error)
        """
        values = [str(v).strip().strip("'\"") for v in values if str(v).strip()]
        # `transaction` covers per-type lookups (get_records_by_lookup searches
        # the unified transaction table with search_type="transaction")
        if record_type == "transaction" or record_type in self.TRANSACTION_RECORD_TYPES:
            lowered = ", ".join("'" + v.lower() + "'" for v in values)
            return f"recordtype IN ({lowered})"

        filters = list(
            dict.fromkeys(
                self.ITEM_RECORD_TYPE_SUITEQL_FILTERS[v]
                for v in values
                if v in self.ITEM_RECORD_TYPE_SUITEQL_FILTERS
            )
        )
        if filters:
            if len(filters) == 1:
                return filters[0]
            return " OR ".join(f"({f})" for f in filters)

        lowered = ", ".join("'" + v + "'" for v in values)
        return f"type IN ({lowered})"

    def _suiteql_where(self, condition, record_type=None):
        """
        Convert NSQL-style conditions into a SuiteQL WHERE clause.
        Verified (4346999-sb1, 2026.1): the REST list q parameter only supports
        field IS "v" + AND; contains/anyof/within/equalto are not supported —
        everything is converted to SuiteQL to achieve full condition capability.
        Supports: is / contains / anyof / within / equalto, joined by AND.
        """
        if not condition:
            return None

        import re

        def _quote(v):
            # SQL string literal: escape single quotes
            return str(v).replace("'", "''")

        def _list_sql(raw):
            # anyof list elements: quoted values are kept and escaped, bare numeric values stay unquoted, everything else is quoted as a string
            quoted = []
            for p in [x.strip() for x in raw.split(",") if x.strip()]:
                if (p.startswith('"') and p.endswith('"')) or (
                    p.startswith("'") and p.endswith("'")
                ):
                    quoted.append("'" + _quote(p.strip("'\"")) + "'")
                elif re.fullmatch(r"-?\d+(\.\d+)?", p):
                    quoted.append(p)
                else:
                    quoted.append("'" + _quote(p) + "'")
            return ", ".join(quoted)

        def _date_sql(raw):
            # within date range elements → TO_DATE('YYYY-MM-DD HH24:MI:SS')
            v = raw.strip().strip('"').split("+")[0].split(".")[0].replace("T", " ")
            return f"TO_DATE('{_quote(v)}', 'YYYY-MM-DD HH24:MI:SS')"

        where_parts = []
        # Split by AND: the lookahead ensures the split point is followed by
        # "field operator" (skips the AND inside BETWEEN); IN is included so a
        # passthrough subquery fragment (e.g. subsidiary filter) stays its own clause
        for clause in re.split(
            r"\s+AND\s+(?=\S+\s+(?:is|contains|anyof|within|equalto|in)\b)",
            condition,
            flags=re.IGNORECASE,
        ):
            clause = clause.strip()
            m = re.fullmatch(r'(\S+)\s+is\s+"([^"]*)"', clause, re.IGNORECASE)
            if m:
                field, value = m.group(1), m.group(2)
                if field.lower() == "type":
                    where_parts.append(self._record_type_filter(record_type, [value]))
                else:
                    where_parts.append(f"{field} = '{_quote(value)}'")
                continue
            m = re.fullmatch(r'(\S+)\s+contains\s+"([^"]*)"', clause, re.IGNORECASE)
            if m:
                where_parts.append(
                    f"LOWER({m.group(1)}) LIKE '%{_quote(m.group(2).lower())}%'"
                )
                continue
            m = re.fullmatch(r"(\S+)\s+anyof\s+\[([^\]]*)\]", clause, re.IGNORECASE)
            if m:
                field = m.group(1)
                if field.lower() == "type":
                    where_parts.append(
                        self._record_type_filter(
                            record_type,
                            [x.strip() for x in m.group(2).split(",") if x.strip()],
                        )
                    )
                else:
                    where_parts.append(
                        f"{field} IN ({_list_sql(m.group(2))})"
                    )
                continue
            m = re.fullmatch(r"(\S+)\s+within\s+\(([^)]*)\)", clause, re.IGNORECASE)
            if m:
                dates = m.group(2).split(",")
                if len(dates) == 2:
                    where_parts.append(
                        f"{m.group(1)} BETWEEN {_date_sql(dates[0])} "
                        f"AND {_date_sql(dates[1])}"
                    )
                continue
            m = re.fullmatch(r"(\S+)\s+equalto\s+(\S+)", clause, re.IGNORECASE)
            if m:
                where_parts.append(f"{m.group(1)} = {m.group(2)}")
                continue
            # Unknown condition format: pass through as is (SuiteQL will report the error)
            where_parts.append(clause)
        return " AND ".join(where_parts) if where_parts else None

    # SuiteQL all-lowercase column names → SOAP camelCase field aliases.
    # Keys returned by SuiteQL are all-lowercase column names, while the
    # downstream compatibility layer (sorting in get_persons/get_items/
    # get_transactions, legacy nsagency logic) reads SOAP camelCase keys;
    # alias fields are added at the search boundary (original lowercase keys
    # are preserved; only additions, no rewrites).
    SUITEQL_KEY_ALIASES = {
        "lastmodifieddate": "lastModifiedDate",
        "datecreated": "createdDate",
        "lastmodified": "lastModified",
    }

    def _normalize_suiteql_keys(self, records):
        """Add SOAP-style camelCase alias keys to SuiteQL search results."""
        for record in records:
            if not isinstance(record, dict):
                continue
            for low, camel in self.SUITEQL_KEY_ALIASES.items():
                if low in record and camel not in record:
                    record[camel] = record[low]
        return records

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def search(self, record_type, condition=None, limit=1000, offset=0, expand_sub_resources=False):
        """
        Search records — replaces SOAP search(search_record, search_preferences).
        Verified: the GET list q parameter only supports IS+AND, so queries are
        uniformly routed through SuiteQL (POST /query/v1/suiteql):
        conditions are converted by _suiteql_where, supporting the full
        is/contains/anyof/within/equalto semantics.
        Return format is compatible with the original implementation: records
        is a dict of column values (keys are SuiteQL column names, all lowercase).
        Note: SuiteQL table names are case-insensitive; expand_sub_resources is
        not supported in SuiteQL (ignored).
        """
        # Table name special case: item subtypes are unified into the item table in SuiteQL
        table = record_type
        if record_type in self.ITEM_RECORD_TYPES:
            table = "item"
        sql = f"SELECT * FROM {table}"
        where = self._suiteql_where(condition, record_type=record_type)
        if where:
            sql += f" WHERE {where}"

        response = requests.post(
            f"{self.rest_services}/query/v1/suiteql",
            auth=self.auth,
            params={"limit": limit, "offset": offset},
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Prefer": "transient",
            },
            data=json.dumps({"q": sql}),
        )
        if response.status_code == 200:
            result = json.loads(response.text)
            total = result.get(
                "totalResults", result.get("total", result.get("count", len(result.get("items", []))))
            )
            return {
                "search_id": self._cache_search_context(
                    {"record_type": record_type, "condition": condition, "limit": limit}
                ),
                "total_records": total,
                "total_pages": math.ceil(total / limit) if limit > 0 else 1,
                "page_index": offset // limit if limit > 0 else 0,
                "records": self._normalize_suiteql_keys(result.get("items", [])),
            }
        self.logger.error(response.content)
        raise Exception(response.content)

    def search_more_with_id(self, search_id, page_index, advance=False):
        """
        REST paginated query — replaces SOAP searchMoreWithId.
        REST does not use a server-side searchId; pagination is done by
        replaying the cached search context through _continue_search.
        """
        return self._continue_search(search_id, page_index, 1000)

    @retry(
        reraise=True,
        wait=wait_exponential(multiplier=1, max=60),
        stop=stop_after_attempt(1),
    )
    def async_search(self, record_type, condition=None, limit=1000, offset=0):
        """
        REST async search — replaces SOAP asyncSearch.
        SuiteQL also supports the Prefer: respond-async header to trigger async
        execution, returning 202 + jobId.
        """
        table = record_type
        if record_type in self.ITEM_RECORD_TYPES:
            table = "item"
        sql = f"SELECT * FROM {table}"
        where = self._suiteql_where(condition, record_type=record_type)
        if where:
            sql += f" WHERE {where}"
        headers = {
            "Prefer": "respond-async",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        response = requests.post(
            f"{self.rest_services}/query/v1/suiteql",
            auth=self.auth,
            params={"limit": limit, "offset": offset},
            headers=headers,
            data=json.dumps({"q": sql}),
        )
        if response.status_code == 202:
            result = json.loads(response.text) if response.text else {}
            # Official: the jobId of a 202 is in the Location response header (.../services/rest/async/v1/job/<id>)
            location = (response.headers or {}).get("Location", "")
            job_id = (
                location.rstrip("/").rsplit("/", 1)[-1]
                if location
                else result.get("jobId")
            )
            self._async_search_cache[str(job_id)] = sql
            self._trim_cache(self._async_search_cache)
            return {
                "job_id": job_id,
                "status": result.get("status", "pending"),
                "percent_completed": result.get("percentCompleted", 0),
                "est_remaining_duration": result.get("estRemainingDuration"),
            }
        if response.status_code == 200:
            # Result returned synchronously
            result = json.loads(response.text)
            total = result.get("total", result.get("count", len(result.get("items", []))))
            return {
                "search_id": self._cache_search_context(
                    {"record_type": record_type, "condition": condition, "limit": limit}
                ),
                "total_records": total,
                "total_pages": math.ceil(total / limit) if limit > 0 else 1,
                "page_index": offset // limit if limit > 0 else 0,
                "records": self._normalize_suiteql_keys(result.get("items", [])),
            }
        self.logger.error(response.content)
        raise Exception(response.content)

    def check_async_status(self, job_id):
        """Check async job status — replaces SOAP checkAsyncStatus (GET /async/v1/job/{jobId})."""
        request_url = f"{self.rest_services}/async/v1/job/{job_id}"
        response = requests.get(request_url, auth=self.auth)
        if response.status_code == 200:
            result = json.loads(response.text)
            return {
                "job_id": result.get("jobId", job_id),
                "status": result.get("status"),
                "percent_completed": result.get("percentCompleted"),
                "est_remaining_duration": result.get("estRemainingDuration"),
            }
        self.logger.error(response.content)
        raise Exception(response.content)

    @search_result_decorator()
    def get_async_result(self, job_id, page_index, advance=False):
        """
        Fetch async job results — replaces SOAP getAsyncResult.
        REST async results are fetched by replaying the original request:
        POST /async/query/v1/suiteql?page=N
        (the original SQL is cached in-process by async_search under the jobId).
        """
        sql = self._async_search_cache.get(str(job_id))
        if not sql:
            raise Exception(
                f"Unknown async job_id ({job_id}); async_search must be executed "
                "in the current session before fetching results."
            )
        response = requests.post(
            f"{self.rest_services}/async/query/v1/suiteql",
            auth=self.auth,
            params={"page": page_index} if page_index else {},
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Prefer": "transient",
            },
            data=json.dumps({"q": sql}),
        )
        if response.status_code == 200:
            result = json.loads(response.text)
            total = result.get(
                "totalResults", result.get("total", result.get("count", len(result.get("items", []))))
            )
            return {
                "search_id": job_id,
                "total_records": total,
                "total_pages": result.get("totalPages", 1),
                "page_index": page_index or 0,
                "records": self._normalize_suiteql_keys(
                    result.get("items", result.get("records", []))
                ),
            }
        self.logger.error(response.content)
        raise Exception(response.content)

    # ======================== Select Values / Metadata ========================

    def get_select_values(self, record_type, field, sublist=None):
        """
        Fetch select values — replaces SOAP getSelectValue.
        Verified (2026.1): the REST metadata-catalog does not provide field-level
        enumerations (selectValuesRef); instead values are reverse-looked-up from
        existing records: SuiteQL locates sample records with a value in that
        field column, GET the record to read {"id","refName"}, and aggregates
        into {refName: id}; results are cached in-process by
        (record_type, field, sublist). Note that REST refName may differ from
        the SOAP enum name (e.g. _availableQty vs "Available Qty"); when they
        differ, a static values mapping is still required.
        """
        cache_key = (record_type, field, sublist)
        if cache_key in self._select_values_cache:
            return self._select_values_cache[cache_key]

        # SuiteQL column names are all lowercase (verified: contactsource/entityid, etc.)
        column = field.lower()
        select_values = {}
        if sublist:
            # sublist row field (e.g. commitInventory on item rows):
            # locate a sample main record via the transactionLine table, then GET and scan row values.
            # The sample query MUST be restricted to the requested transaction
            # type: transactionLine spans ALL transaction types, so an
            # unfiltered MIN(transaction) can return e.g. an itemFulfillment
            # id and the follow-up GET /record/v1/salesOrder/{tid} fails with
            # "Transaction type specified is incorrect" (production
            # 2026-12-23). transaction.recordtype is verified lowercase.
            if record_type in self.TRANSACTION_RECORD_TYPES:
                suiteql = (
                    f"SELECT {column} AS v, MIN(transaction) AS tid "
                    f"FROM transactionLine WHERE {column} IS NOT NULL "
                    f"AND transaction IN (SELECT id FROM transaction "
                    f"WHERE recordtype = '{record_type.lower()}') "
                    f"GROUP BY {column}"
                )
                rows = self.execute_suiteql(suiteql, limit=10)
                for row in (rows or {}).get("items", [])[:5]:
                    try:
                        record = self.get_record(record_type, str(row.get("tid")))
                    except Exception:
                        # Sampling must stay lightweight and per-sample tolerant
                        self.logger.exception(
                            "Select-value sampling GET failed for %s/%s (tid=%s)",
                            record_type,
                            field,
                            row.get("tid"),
                        )
                        continue
                    if not record:
                        continue
                    # REST GET returns the sublist either as {"items": [...]}
                    # or as a plain list depending on the record; handle both
                    sub_items = record.get("item") or {}
                    if isinstance(sub_items, dict):
                        sub_items = sub_items.get("items", [])
                    for line in sub_items:
                        ref = line.get(field)
                        if isinstance(ref, dict) and ref.get("refName"):
                            select_values[ref["refName"]] = str(ref.get("id"))
        else:
            # Main record field: group by field value, GET one sample record per group to reverse-look-up refName
            try:
                suiteql = (
                    f"SELECT {column} AS v, MIN(id) AS mid FROM {record_type} "
                    f"WHERE {column} IS NOT NULL GROUP BY {column}"
                )
                rows = self.execute_suiteql(suiteql, limit=1000)
                for row in (rows or {}).get("items", [])[:50]:
                    record = self.get_record(record_type, str(row.get("mid")))
                    ref = (record or {}).get(field)
                    if isinstance(ref, dict) and ref.get("refName"):
                        select_values[ref["refName"]] = str(ref.get("id"))
            except Exception:
                # Fields that exist on the record but have no SuiteQL column
                # (e.g. contactSource/customForm on contact, verified
                # 2026-12-18) cannot be grouped. Fall back to sampling recent
                # records and reading the field back via GET — the closest
                # REST counterpart of the SOAP getSelectValue enumeration
                # (the record API has no select-options endpoint, verified).
                # Plain GETs without sub-resource expansion: expansion
                # multiplies the request count ~3x and triggers connection
                # resets under load (verified 2026-12-18). Sampling failures
                # on individual records are skipped, not fatal.
                rows = self.execute_suiteql(
                    f"SELECT id FROM {record_type} "
                    f"ORDER BY lastmodifieddate DESC",
                    limit=20,
                )
                for row in (rows or {}).get("items", []):
                    try:
                        response = requests.get(
                            f"{self.rest_services}/record/v1/"
                            f"{record_type}/{row.get('id')}",
                            auth=self.auth,
                            headers={"Accept": "application/json"},
                            timeout=30,
                        )
                        if response.status_code != 200:
                            continue
                        record = response.json()
                    except Exception:
                        continue
                    ref = record.get(field)
                    if isinstance(ref, dict) and ref.get("refName"):
                        select_values[ref["refName"]] = str(ref.get("id"))

        self._select_values_cache[cache_key] = select_values
        return select_values

    def get_schema_for_field(self, record_type):
        """Get the record type schema to inspect available fields."""
        return self.get_schema(record_type)

    # ======================== Deleted record query ========================

    def get_deleted(self, record_type, cut_date=None, end_date=None, page_index=1, limit=1000):
        """
        Query deleted records — replaces SOAP getDeleted.
        Official REST mapping: SuiteQL query on the DeletedRecord table,
        filtered by scriptid (the record type's internal script id, lowercase),
        with the record id taken from the recordid column.
        """
        assert cut_date and end_date, "cut_date and end_date are required!!!"
        begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
        end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")

        suiteql = (
            f"SELECT recordid AS id, type, deleteddate, scriptid "
            f"FROM DeletedRecord "
            f"WHERE deleteddate BETWEEN TO_DATE('{begin.strftime('%Y-%m-%d %H:%M:%S')}', 'YYYY-MM-DD HH24:MI:SS') "
            f"AND TO_DATE('{end.strftime('%Y-%m-%d %H:%M:%S')}', 'YYYY-MM-DD HH24:MI:SS') "
            f"AND scriptid = '{record_type.lower()}'"
        )

        offset = (page_index - 1) * limit
        result = self.execute_suiteql(suiteql, limit=limit, offset=offset)

        if result and result.get("items"):
            total = len(result["items"])
            return {
                "total_records": total,
                "total_pages": math.ceil(total / limit),
                "page_index": page_index,
                "page_size": limit,
                "records": result["items"],
            }
        return None

    # ======================== SuiteQL queries ========================

    def execute_suiteql(self, suiteql, limit=None, offset=None):
        """Execute a SuiteQL query — REST POST /query/v1/suiteql."""
        request_url = f"{self.rest_services}/query/v1/suiteql"
        params = {}
        if limit:
            params["limit"] = limit
        if offset:
            params["offset"] = offset

        response = requests.post(
            request_url,
            auth=self.auth,
            headers={"prefer": "transient", "Content-Type": "application/json"},
            data=json.dumps({"q": suiteql}),
            params=params,
        )
        if response.status_code == 200:
            return json.loads(response.text)
        if response.status_code == 404:
            return None
        self.logger.error(response.content)
        raise Exception(response.content)

    # ======================== Compatibility methods (for legacy callers) ========================

    def get_records_by_condition(self, record_type, condition, limit=None, offset=None):
        """Legacy Record-API list shape ({"items": [...], "count": n}).

        Kept for legacy RESTConnector consumers: `condition` is passed through
        as the raw q parameter of GET /record/v1/{record_type}; use
        execute_suiteql for SuiteQL queries instead.
        """
        request_url = f"{self.rest_services}/record/v1/{record_type}"
        params = {}
        if condition:
            params = {"q": condition}

        if limit and offset:
            params.update(
                {
                    "limit": limit,
                    "offset": offset,
                }
            )
        response = requests.get(request_url, auth=self.auth, params=params)

        if response.status_code == 200:
            return json.loads(response.text)

        self.logger.error(response.content)
        raise Exception(response.content)

    def get_data_type(self, data_type):
        """
        Compatibility method: in SOAP this returned a zeep type; not needed in REST.
        Returns a simple factory function that converts kwargs into a dict.
        """
        def _factory(**kwargs):
            return {k: v for k, v in kwargs.items() if v is not None}
        return _factory

    def attach(self, attach_to_id, attach_to_type, attached_id, attached_type):
        """
        Attach a record — replaces SOAP attach(AttachReference).
        REST has no direct equivalent of attach; implemented by updating the
        target record's sublist.
        """
        # For scenarios such as file attachment, update the target record to reference the attached record
        # The concrete implementation depends on the business scenario
        record = {}
        if attached_type == "file":
            record.update({"file": {"id": str(attached_id)}})
        self.update(attach_to_type, attach_to_id, record)
        return True

    # ======================== Record lookup methods ========================

    def get_record(self, record_type, record_id, use_external_id=False):
        """Get a single record — replaces SOAP get_record."""
        return self.get(record_type, record_id, use_external_id=use_external_id)

    def get_record_id(self, record_type, field, value):
        """Find a record ID by field value — replaces SOAP get_record_id."""
        if record_type.startswith("customlist"):
            record = self.get_custom_list(record_type)
            if record:
                for item in record.get("customValueList", {}).get("items", []):
                    if item.get("value") == value:
                        return item.get("valueId")
            return None

        if record_type.startswith("customrecord"):
            rec_type_id = self.custom_records.get(record_type)
            record = self.get_custom_record(record_type, rec_type_id, field, value)
            if record:
                return record.get("id")
            return None

        if record_type in self.lookup_record_fields.keys():
            record_lookup = self.lookup_record_fields.get(record_type)
            if field == record_lookup["field"]:
                record = self.get_record_by_lookup(
                    record_type, field, value
                )
                if record:
                    return record.get("id")
                return None
            else:
                record = self.get_record_by_variables(
                    record_type,
                    **{field: value},
                )
                if record:
                    return record.get("id")
                return None

        # Legacy fallback for record types missing from the mapping config:
        # query the Record API list endpoint directly (previous RESTConnector
        # behavior), e.g. get_record_id("shipItem", "displayName", "UPS").
        records = self.get_records_by_condition(record_type, f'{field} is "{value}"')
        items = (records or {}).get("items", [])
        if items:
            return items[0].get("id")
        return None

    def get_custom_list(self, script_id):
        """Get a custom list — replaces SOAP get_custom_list.
        REST live path (verified 2026-12-11): SuiteQL exposes each custom
        list's values in a per-list table named after the list's lowercase
        script id (e.g. SELECT id, name FROM customlistact_type_list); the
        generic customList table only exposes name/scriptid. Inactive values
        are filtered out to avoid invalid writes."""
        rows = self.execute_suiteql(
            f"SELECT id, name FROM {script_id.lower()} "
            f"WHERE isinactive = 'F'",
            limit=1000,
        ) or {}
        return {
            "customValueList": {
                "items": [
                    {"value": row.get("name"), "valueId": row.get("id")}
                    for row in rows.get("items", [])
                ]
            }
        }

    def get_custom_record(self, record_type, rec_type_id, field, value):
        """Get a custom record — replaces SOAP get_custom_record.
        SuiteQL exposes custom record tables by their lowercase script id;
        the customrecord+number form (e.g. customrecord164) is not a valid
        table name (verified 2026-12-18: 'Invalid search type'). The
        rec_type_id form is kept only for the REST internal-id GET path."""
        if field == "internalId":
            return self.get(f"customrecord{rec_type_id}", value)
        else:
            condition = f'{field} is "{value}"'
            result = self.search(record_type, condition=condition, limit=1)
            if result["total_records"] > 0:
                return result["records"][-1]
            return None

    def get_custom_records(self, _records, **kwargs):
        """Custom record sort and truncate — same logic as SOAP."""
        limit = int(kwargs.get("limit", 1000))
        records = []
        _records = sorted(_records, key=lambda x: x["lastModified"], reverse=True)
        while len(_records):
            if (
                len(records) >= limit
                and records[len(records) - 1]["lastModified"]
                != _records[len(_records) - 1]["lastModified"]
            ):
                break
            _record = _records.pop()
            records.append(_record)
        return records

    @search_result_decorator()
    def get_custom_record_result(self, rec_type_id, **kwargs):
        """Get custom record search results — replaces SOAP get_custom_record_result."""
        record_type = f"customrecord{rec_type_id}"

        if kwargs.get("search_id") and kwargs.get("page_index"):
            # REST pagination is done by replaying the cached search context (original conditions preserved)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], kwargs.get("limit", 1000)
            )

        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")

        assert cut_date and end_date, "cut_date and end_date are required!!!"
        begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
        end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")

        condition = (
            f'lastModifiedDate within ('
            f'"{begin.strftime(rest_datetime_format)}", '
            f'"{end.strftime(rest_datetime_format)}")'
        )

        if kwargs.get("async", False):
            return self.async_search(record_type, condition=condition)

        return self.search(record_type, condition=condition)

    def _subsidiary_filter_subquery(self, record_type, subsidiary_id, table=None):
        """SuiteQL passthrough fragment filtering by subsidiary.

        Verified (4346999-sb1, 2026.1): the subsidiary column is not exposed
        to unaliased SELECT/WHERE on transaction/customer/item, but it works
        with a table alias; _suiteql_where passes unknown fragments through.
        `table` overrides the queried table when record_type is a logical
        type name (e.g. purchaseOrder -> transaction).
        """
        value = str(subsidiary_id).replace("'", "''")
        return (
            f"id IN (SELECT t2.id FROM {table or record_type} t2 "
            f"WHERE t2.subsidiary = '{value}')"
        )

    def get_records_by_lookup(
        self, record_type, field, value, operator="contains"
    ):
        """
        Find multiple records by field value — replaces SOAP get_records_by_lookup.
        Uses NSQL queries in REST; no longer depends on search_data_type.
        """
        # Build the NSQL condition
        if field is None and value is None and operator is None:
            condition = None
        elif field.startswith("cust"):
            # Custom field query
            condition = f'{field} is "{value}"'
        elif field == "otherRefNum":
            condition = f'{field} equalto {value}'
        elif isinstance(value, list):
            # Multi-value query — convert the reference list into an ID list
            ids = []
            for v in value:
                if isinstance(v, dict):
                    ids.append(str(v.get("internalId", v.get("id", ""))))
                elif isinstance(v, str):
                    ids.append(v)
                else:
                    ids.append(str(v))
            condition = f'{field} anyof [{", ".join(ids)}]'
        else:
            # String query
            if operator == "is":
                condition = f'{field} is "{value.strip() if isinstance(value, str) else value}"'
            elif operator == "contains":
                condition = f'{field} contains "{value.strip() if isinstance(value, str) else value}"'
            elif operator == "anyOf":
                condition = f'{field} anyof ["{value}"]'
            else:
                condition = f'{field} {operator} "{value.strip() if isinstance(value, str) else value}"'

        # Add a type filter for Transaction types
        if record_type in self.TRANSACTION_RECORD_TYPES:
            if condition:
                condition += f' AND type anyof ["{record_type}"]'
            else:
                condition = f'type anyof ["{record_type}"]'

        # Transaction-type lookups uniformly go through the transaction table: per-type tables (e.g. salesOrder) lack
        # a recordtype column, while _suiteql_where maps the type condition to recordtype
        search_type = (
            "transaction"
            if record_type in self.TRANSACTION_RECORD_TYPES
            else record_type
        )
        result = self.search(search_type, condition=condition, limit=1000)
        if result["total_records"] > 0:
            return result["records"]
        return None

    def get_record_by_lookup(
        self, record_type, field, value, operator="contains"
    ):
        """Find a single record by field value — replaces SOAP get_record_by_lookup."""
        records = self.get_records_by_lookup(
            record_type, field, value, operator=operator
        )
        if records:
            if len(records) > 1:
                # Exclude sub-records (records without a parent take priority)
                for record in records:
                    if not record.get("parent"):
                        return record
            return records[0]
        return None

    def get_record_by_variables(self, record_type, **kwargs):
        """Find a record by variables — replaces SOAP get_record_by_variables."""
        record_lookup = self.lookup_record_fields.get(record_type)
        
        # Look up by internalId
        if kwargs.get("id"):
            return self.get_record(record_type, kwargs.get("id"))

        # Look up by externalId
        if kwargs.get("externalId"):
            return self.get_record(
                record_type, kwargs.get("externalId"), use_external_id=True
            )

        # Look up by the configured lookup field
        value = kwargs.get(record_lookup["field"]) if record_lookup else None
        if value is not None:
            field = record_lookup["field"]
        else:
            keys = list(
                filter(
                    lambda x: x not in ["id", "externalId", "operator"],
                    kwargs.keys(),
                )
            )
            assert len(keys) > 0, "Miss required variables!!!"
            field = keys[0]
            value = kwargs.get(field)

        variables = {
            "record_type": record_type,
            "field": field,
            "value": kwargs.get(field),
        }
        if kwargs.get("operator"):
            variables.update({"operator": kwargs.get("operator")})
        return self.get_record_by_lookup(**variables)

    # ======================== Custom fields ========================

    def get_custom_fields(self, record_type, _custom_fields, sublist=None):
        """
        Build custom fields — replaces SOAP get_custom_fields.
        In REST, custom fields are used directly as keys of the JSON dict; no
        CustomFieldList wrapper is needed.
        """
        if _custom_fields is None:
            return {}

        custom_fields = {}
        for script_id, value in _custom_fields.items():
            # Look up the internal id of a select value
            if script_id in self.lookup_select_values.keys():
                if type(value) is list and len(value) > 0:
                    # Multi-select field
                    ids = [
                        {"id": self.get_select_value_id(
                            i, script_id, record_type=record_type, sublist=sublist
                        )}
                        for i in value
                    ]
                    if self.lookup_select_values.get(script_id, {}).get(
                        "multi_select"
                    ):
                        custom_fields[script_id] = {"items": ids}
                    else:
                        custom_fields[script_id] = ids
                else:
                    # Single-select field
                    id_ = self.get_select_value_id(
                        value, script_id, record_type=record_type, sublist=sublist
                    )
                    if self.lookup_select_values.get(script_id, {}).get(
                        "multi_select"
                    ):
                        # List/MultiSelect fields require the {"items": [...]}
                        # wrapper (verified 2026-12-11); a bare {"id": ...}
                        # object or list is rejected with INVALID_CONTENT.
                        custom_fields[script_id] = {"items": [{"id": id_}]}
                    else:
                        custom_fields[script_id] = {"id": id_}
            else:
                # Plain fields are assigned directly
                if type(value) == bool:
                    custom_fields[script_id] = value
                elif type(value) == datetime:
                    custom_fields[script_id] = value.strftime(rest_datetime_format)
                elif type(value) in (int, float) or isinstance(value, Decimal):
                    # Numeric fields must stay JSON numbers: REST rejects the
                    # stringified form on Number fields with INVALID_VALUE
                    # (verified 2026-12-18, e.g. custentity_annual_revenue).
                    # Pipeline Decimals (DynamoDB) follow the same rule.
                    custom_fields[script_id] = (
                        value if type(value) in (int, float) else float(value)
                    )
                else:
                    value = str(value)
                    if datetime_format_regex.match(value):
                        custom_fields[script_id] = datetime.strptime(
                            value, datetime_format
                        ).strftime(rest_datetime_format)
                    else:
                        custom_fields[script_id] = value[:4000]
        return custom_fields

    def get_search_custom_fields(self, custom_fields, record_type):
        """
        Build search custom field conditions — replaces SOAP get_search_custom_fields.
        Converted into NSQL condition fragments in REST.
        """
        if custom_fields is None:
            return None

        conditions = []
        for script_id, value in custom_fields.items():
            if script_id in self.lookup_select_values.keys():
                # Multi-select field
                ids = [
                    str(self.get_select_value_id(i, script_id, record_type=record_type))
                    for i in value
                ]
                conditions.append(f'{script_id} anyof [{", ".join(ids)}]')
            else:
                if type(value) == bool:
                    conditions.append(f'{script_id} is {"true" if value else "false"}')
                elif (
                    type(value) is list
                    and len(value) == 2
                    and type(value[0]) == datetime
                    and type(value[1]) == datetime
                ):
                    conditions.append(
                        f'{script_id} within ('
                        f'"{value[0].strftime(rest_datetime_format)}", '
                        f'"{value[1].strftime(rest_datetime_format)}")'
                    )
                elif (
                    type(value) is list
                    and len(value) == 2
                    and datetime_format_regex.match(value[0])
                    and datetime_format_regex.match(value[1])
                ):
                    conditions.append(
                        f'{script_id} within ('
                        f'"{datetime.strptime(value[0], datetime_format).strftime(rest_datetime_format)}", '
                        f'"{datetime.strptime(value[1], datetime_format).strftime(rest_datetime_format)}")'
                    )
                else:
                    conditions.append(f'{script_id} is "{value}"')

        return " AND ".join(conditions) if conditions else None

    # ======================== Address methods ========================

    def get_address(self, address, addresses=[], default=None):
        """
        Build an address — replaces SOAP get_address.
        In REST an address is a JSON dict; references use the {"id": "X"} format.
        """
        # Use the NetSuite default billing/shipping address
        if default is not None:
            if default == "billing":
                _addresses = list(
                    filter(
                        lambda addr: addr.get("addressBookAddress") is not None
                        and addr.get("defaultBilling") == True,
                        addresses,
                    )
                )
            elif default == "shipping":
                _addresses = list(
                    filter(
                        lambda addr: addr.get("addressBookAddress") is not None
                        and addr.get("defaultShipping") == True,
                        addresses,
                    )
                )
            else:
                raise Exception(
                    f"The default address type ({default}) is not supported."
                )

            if len(_addresses) > 0:
                return {"id": str(_addresses[0].get("id"))}

        if not (
            address.get("city")
            and address.get("state")
            and address.get("zip")
            and address.get("country")
        ):
            return None

        _address = self.get_addr(address, addresses)
        if _address is None:
            # Create a new address dict
            country = address.pop("country")
            return {
                k: v
                for k, v in {
                    **address,
                    "country": {"id": self._rest_country(country)},
                }.items()
                if k in (
                    "addressee",
                    "attention",
                    "addrPhone",
                    "addr1",
                    "addr2",
                    "addr3",
                    "city",
                    "state",
                    "zip",
                    "country",
                )
            }
        return {"id": str(_address.get("id"))}

    def _rest_country(self, country):
        """Translate a SOAP-style country enum (_unitedStates) to the REST
        ISO code (US) via the inverse of the COUNTRIES setting mapping;
        REST rejects SOAP enum values on address country (verified
        2026-12-18: 'Invalid Field Value _unitedStates')."""
        if country and str(country).startswith("_"):
            countries = self.setting.get("COUNTRIES") or {}
            inverse = {v: k for k, v in countries.items()}
            return inverse.get(country, country)
        return country

    def get_addr(self, address, addresses):
        """Address matching — replaces SOAP get_addr."""
        addresses = list(
            filter(lambda addr: addr.get("addressBookAddress") is not None, addresses)
        )

        # Match by city, state, zip, country
        _addresses = list(
            filter(
                lambda addr: (
                    addr["addressBookAddress"].get("city", "").upper()
                    == address["city"].strip().upper()
                    and addr["addressBookAddress"].get("state", "").upper()
                    == address["state"].strip().upper()
                    and addr["addressBookAddress"].get("zip", "").upper()
                    == address["zip"].strip().upper()
                    and addr["addressBookAddress"]
                    .get("country", {"id": ""})
                    .get("id", "")
                    .upper()
                    == address["country"].strip().upper()
                ),
                addresses,
            )
        )

        # Match by state, zip, country
        if len(_addresses) == 0:
            _addresses = list(
                filter(
                    lambda addr: (
                        addr["addressBookAddress"].get("state", "").upper()
                        == address["state"].strip().upper()
                        and addr["addressBookAddress"].get("zip", "").upper()
                        == address["zip"].strip().upper()
                        and addr["addressBookAddress"]
                        .get("country", {"id": ""})
                        .get("id", "")
                        .upper()
                        == address["country"].strip().upper()
                    ),
                    addresses,
                )
            )

        # Match by city, zip, country
        if len(_addresses) == 0:
            _addresses = list(
                filter(
                    lambda addr: (
                        addr["addressBookAddress"].get("city", "").upper()
                        == address["city"].strip().upper()
                        and addr["addressBookAddress"].get("zip", "").upper()
                        == address["zip"].strip().upper()
                        and addr["addressBookAddress"]
                        .get("country", {"id": ""})
                        .get("id", "")
                        .upper()
                        == address["country"].strip().upper()
                    ),
                    addresses,
                )
            )

        if len(_addresses) == 0:
            return None

        return self.get_addr_by_full_addr(address, _addresses)

    def get_addr_by_full_addr(self, address, _addresses):
        """Full-address matching — replaces SOAP get_addr_by_full_addr."""
        full_addr = " ".join(
            [
                (address.get("addr1") or "").strip(),
                (address.get("addr2") or "").strip(),
                (address.get("addr3") or "").strip(),
            ]
        ).strip()

        elements = [
            element
            for element in full_addr.replace("\n", " ").split(" ")
            if element != ""
        ]
        obj_list = [{"addr": addr, "match": 0} for addr in _addresses]
        for obj in obj_list:
            for element in elements:
                for field in ("addr1", "addr2", "addr3"):
                    val = obj["addr"]["addressBookAddress"].get(field, "")
                    if val and element.upper() in val.upper():
                        obj["match"] += 1

        matched_obj = max(obj_list, key=lambda obj: obj["match"])
        if matched_obj["match"] > 0:
            return matched_obj["addr"]
        return None

    # ======================== Business logic methods ========================

    def get_customer(self, ext_customer_id, ns_customer_id, entity=None):
        """Get/create a customer — replaces SOAP get_customer."""
        assert ext_customer_id or ns_customer_id, "Customer id is required."
        customer = self.get_record_by_variables(
            "customer",
            **{
                "externalId": ext_customer_id,
                self.lookup_record_fields["customer"]["field"]: ns_customer_id,
            },
        )
        if customer is not None:
            self.logger.info(
                f"Customer: {customer.get('email')}/{customer.get('id')} "
                f"by {ns_customer_id}/{ext_customer_id}."
            )
            return customer

        # Create the customer
        if self.setting.get("CREATE_CUSTOMER", False) and entity:
            _customer = {
                "email": entity.get("email"),
                "addresses": [entity.get("billingAddress")],
                "externalId": ext_customer_id,
                "subsidiary": entity.get("subsidiary"),
                "entityStatus": entity.get("entityStatus"),
                "entityId": ns_customer_id,
                "externalId": ext_customer_id,
            }
            if entity.get("firstName") and entity.get("lastName"):
                _customer.update(
                    {
                        "isPerson": True,
                        "firstName": entity.get("firstName"),
                        "lastName": entity.get("lastName"),
                    }
                )
            elif entity.get("companyName"):
                _customer.update(
                    {
                        "isPerson": False,
                        "companyName": entity.get("companyName"),
                    }
                )
            else:
                raise Exception("Miss variables to create a customer!!!")

            customer_id = self.insert_update_person("customer", _customer)
            customer = self.get_record("customer", customer_id)
            self.logger.info(
                f"Customer: {customer.get('email')}/{customer.get('id')} "
                f"by {ns_customer_id}/{ext_customer_id}."
            )
            return customer

        raise Exception(
            f"Cannot find the customer with entity_id ({ns_customer_id}), "
            f"or external_id ({ext_customer_id})."
        )

    def get_lookup_select_values(self, entity, record_type=None):
        """Get lookup select values — replaces SOAP get_lookup_select_values."""
        if not entity:
            return {}

        result = {}
        for key in entity.keys():
            if key in self.lookup_select_values.keys():
                result[key] = {
                    "id": self.get_select_value_id(
                        entity[key], key, record_type=record_type
                    )
                }
            else:
                result[key] = entity[key]

        return result

    def get_select_value_id(self, value, field, record_type=None, sublist=None):
        """Get a select value ID — replaces SOAP get_select_value_id."""
        try:
            if self.lookup_select_values.get(field):
                if self.lookup_select_values[field].get(
                    "values"
                ) and self.lookup_select_values[field]["values"].get(value):
                    return self.lookup_select_values[field]["values"].get(value)

                if self.lookup_select_values[field].get("record_type"):
                    return self.get_record_id(
                        self.lookup_select_values[field]["record_type"],
                        self.lookup_select_values[field]["field"],
                        value,
                    )

            select_values = self.get_select_values(record_type, field, sublist=sublist)
            id = select_values.get(value)
            assert (
                id is not None
            ), f"Cannot find the select value ({value}) with the field ({field}) and record type ({record_type})."
            return id
        except Exception as e:
            raise Exception(
                f"Cannot find the field ({field}) and record type ({record_type}) in the configuration."
            )

    def insert_update_task(self, task):
        """Insert/update a task — replaces SOAP insert_update_task."""
        # Get/create the customer
        ext_customer_id = task.pop("extCustomerId", None)
        ns_customer_id = task.pop("nsCustomerId", None)
        customer = self.get_customer(ext_customer_id, ns_customer_id, task)
        task.update({"company": {"id": str(customer.get("id"))}})

        # Get lookup select values
        task = self.get_lookup_select_values(task, record_type="task")

        # Contact list
        if task.get("contacts"):
            contact_customers = [
                self.get_customer(
                    contact.pop("extCustomerId", None),
                    contact.pop("nsCustomerId", None),
                    contact,
                )
                for contact in task.pop("contacts", [])
            ]
            task_contacts = []
            for contact_customer in contact_customers:
                if contact_customer.get("isPerson") == False:
                    task_contacts.append(
                        {"company": {"id": str(contact_customer.get("id"))}}
                    )
                else:
                    task_contacts.append(
                        {"contact": {"id": str(contact_customer.get("id"))}}
                    )
            task.update({"contactList": {"items": task_contacts, "replaceAll": True}})

        # Task custom fields
        _custom_fields = task.pop("customFields", {})
        custom_fields = self.get_custom_fields("task", _custom_fields)
        if custom_fields:
            task.update(custom_fields)

        # Related transaction
        if task.get("transaction_record_type"):
            transaction_record_type = task.get("transaction_record_type")
            record_lookup = self.lookup_record_fields.get(transaction_record_type)
            record_lookup_value = task.get(record_lookup["field"])
            if record_lookup_value is None:
                record_lookup_value = _custom_fields.get(record_lookup["field"])
            record = self.get_record_by_variables(
                transaction_record_type,
                **{record_lookup["field"]: record_lookup_value},
            )
            task.update(
                {
                    "transaction": {
                        "id": str(record.get("id")),
                        "type": transaction_record_type,
                    }
                }
            )

        self.logger.info(task)

        if task.get("externalId"):
            record = self.upsert("task", task.get("externalId"), task, use_external_id=True)
            return record.get("id") if isinstance(record, dict) else task["externalId"]

        record_lookup = self.lookup_record_fields.get("task")
        record_lookup_value = task.get(record_lookup["field"])
        if record_lookup_value is None:
            record_lookup_value = _custom_fields.get(record_lookup["field"])
        record = self.get_record_by_variables(
            "task",
            **{record_lookup["field"]: record_lookup_value},
        )
        if record:
            task.update({"id": str(record.get("id"))})
            self.update("task", record.get("id"), task)
            return record.get("id")

        record = self.add("task", task)
        return record.get("id") if isinstance(record, dict) else None

    def get_bin(self, bin_number, location_internal_id):
        """Get a bin — replaces SOAP get_bin."""
        condition = (
            f'binnumber is "{bin_number}" '
            f'AND location anyof [{location_internal_id}]'
        )
        result = self.search("bin", condition=condition, limit=1)
        if result["total_records"] > 0:
            return result["records"][-1]
        return None

    def get_inventory_number_for_deduction(
        self, item, lot_no_loc, location_internal_id=None
    ):
        """Get the inventory number for deduction — replaces SOAP get_inventory_number_for_deduction."""
        records = self.get_inventory_numbers(**{"item_internal_id": item["id"]})
        if records is None:
            return None

        _records = list(
            filter(
                lambda x: x.get("status") == "Available"
                and x.get("inventoryNumber") == lot_no_loc["lot_no"],
                records,
            )
        )
        if len(_records) == 0:
            return None

        inventory_number = _records[-1]
        inventory_assignment = {
            "issueInventoryNumber": {"id": str(inventory_number.get("id"))},
            "quantity": lot_no_loc["deduct_qty"],
        }

        if lot_no_loc.get("bin_number") and location_internal_id:
            bin_record = self.get_bin(lot_no_loc.get("bin_number"), location_internal_id)
            if bin_record is not None:
                inventory_assignment["binNumber"] = {"id": str(bin_record.get("id"))}

        return inventory_assignment

    def get_inventory_number_for_adjustment(
        self, item, lot_no_loc, location_internal_id=None
    ):
        """Get the inventory number for adjustment — replaces SOAP get_inventory_number_for_adjustment."""
        inventory_assignment = {
            "receiptInventoryNumber": lot_no_loc["lot_no"],
            "quantity": lot_no_loc["adjust_qty"],
        }
        if lot_no_loc.get("bin_number") and location_internal_id:
            bin_record = self.get_bin(lot_no_loc.get("bin_number"), location_internal_id)
            if bin_record is not None:
                inventory_assignment["binNumber"] = {"id": str(bin_record.get("id"))}
        return inventory_assignment

    def get_inventory_number_for_transfer(
        self, item, lot_no_loc, location_internal_id=None
    ):
        """Get the inventory number for transfer — replaces SOAP get_inventory_number_for_transfer."""
        records = self.get_inventory_numbers(**{"item_internal_id": item["id"]})
        if records is None:
            return None

        _records = list(
            filter(
                lambda x: x.get("status") == "Available"
                and x.get("inventoryNumber") == lot_no_loc["lot_no"],
                records,
            )
        )
        if len(_records) == 0:
            return None

        inventory_number = _records[-1]
        inventory_assignment = {
            "issueInventoryNumber": {"id": str(inventory_number.get("id"))},
            "quantity": lot_no_loc["transfer_qty"],
        }

        if lot_no_loc.get("bin_number") and location_internal_id:
            bin_record = self.get_bin(lot_no_loc.get("bin_number"), location_internal_id)
            if bin_record is not None:
                inventory_assignment["binNumber"] = {"id": str(bin_record.get("id"))}

        if lot_no_loc.get("to_bin_number") and location_internal_id:
            to_bin = self.get_bin(lot_no_loc.get("to_bin_number"), location_internal_id)
            if to_bin is not None:
                inventory_assignment["toBinNumber"] = {"id": str(to_bin.get("id"))}

        return inventory_assignment

    def get_transaction_items(self, record_type, _items, pricelevel=None, status=None):
        """Build transaction line items — replaces SOAP get_transaction_items."""
        message = None
        transaction_items = []

        # Look up the pricelevel
        pricelevel_record = None
        if pricelevel:
            pricelevel_record = self.get_record_by_variables(
                "priceLevel", **{"name": pricelevel}
            )

        for _item in _items:
            sku = _item.get("sku")
            if isinstance(sku, str):
                # SuiteQL itemid = '...' is case-insensitive but NOT tolerant
                # of leading/trailing whitespace (verified 2026-12-23: exact
                # match OK, "sku " misses, TRIM() recovers); pipeline SKUs
                # carrying padding silently missed every line item and
                # surfaced as NetSuite 400 "You must enter at least one line
                # item". Strip before the lookup.
                sku = sku.strip()
            qty = _item.get("qty")
            commit_inventory = _item.get("commitInventory")
            lot_no_locs = _item.get("lot_no_locs")
            item_record_type = _item.get("itemRecordType", "inventoryItem")

            # Look up the item
            item = self.get_record_by_variables(
                item_record_type,
                **{
                    self.lookup_record_fields[item_record_type]["field"]: sku,
                    "operator": "is",
                },
            )

            if item is not None:
                transaction_item = {
                    "item": {"id": str(item.get("id"))},
                    # REST rejects stringified numbers on Float fields
                    # (verified 2026-12-18: quantity '100.0000' INVALID_VALUE)
                    "quantity": float(qty),
                }

                if _item.get("location"):
                    location = self.get_record_by_variables(
                        "location", **{"name": _item.get("location")}
                    )
                    if location:
                        transaction_item["location"] = {"id": str(location.get("id"))}

                # Compute the price level or custom price
                difference = -1
                if pricelevel_record is not None and item.get("pricingMatrix"):
                    _prices = list(
                        filter(
                            lambda p: p.get("priceLevel", {}).get("id")
                            == str(pricelevel_record.get("id")),
                            item["pricingMatrix"].get("pricing", []),
                        )
                    )
                    if len(_prices) > 0:
                        _price = min(
                            list(
                                filter(
                                    lambda p: p.get("quantity") is None
                                    or (p.get("quantity") is not None and float(p.get("quantity", 0)) <= float(qty)),
                                    _prices[0].get("priceList", {}).get("price", []),
                                )
                            ),
                            key=lambda p: float(p.get("value", 0)),
                        )
                        difference = (
                            float(_price["value"]) - float(_item["price"])
                            if _item.get("price") is not None
                            else 0
                        )

                    if difference == 0:
                        transaction_item["price"] = {"id": str(pricelevel_record.get("id"))}

                if difference != 0 and _item.get("price") is not None:
                    transaction_item["price"] = {"id": "-1"}
                    # REST rejects stringified numbers on Float fields
                    transaction_item["rate"] = float(_item["price"])

                # Compute the subtotal
                if _item.get("price") is not None:
                    transaction_item["amount"] = float(qty) * float(_item["price"])

                # Line item custom fields
                item_custom_fields = self.get_custom_fields(
                    record_type, _item.pop("customFields", {}), sublist="itemList"
                )
                if item_custom_fields:
                    transaction_item.update(item_custom_fields)

                # commitInventory
                if commit_inventory:
                    transaction_item["commitInventory"] = {
                        "id": self.get_select_value_id(
                            commit_inventory,
                            "commitInventory",
                            "salesOrder",
                            sublist="itemList",
                        )
                    }

                # Inventory assignments
                if lot_no_locs:
                    inventory_assignments = []
                    for lot_no_loc in lot_no_locs:
                        inventory_assignment = None
                        if record_type in ["salesOrder", "itemFulfillment"]:
                            inventory_assignment = (
                                self.get_inventory_number_for_deduction(
                                    item,
                                    lot_no_loc,
                                    location_internal_id=(
                                        transaction_item.get("location", {}).get("id")
                                        if _item.get("location")
                                        else None
                                    ),
                                )
                            )
                        elif record_type in ["purchaseOrder", "itemReceipt"]:
                            inventory_assignment = (
                                self.get_inventory_number_for_adjustment(
                                    item,
                                    lot_no_loc,
                                    location_internal_id=(
                                        transaction_item.get("location", {}).get("id")
                                        if _item.get("location")
                                        else None
                                    ),
                                )
                            )
                        elif record_type in ["binTransfer"]:
                            inventory_assignment = (
                                self.get_inventory_number_for_transfer(
                                    item,
                                    lot_no_loc,
                                    location_internal_id=(
                                        transaction_item.get("location", {}).get("id")
                                        if _item.get("location")
                                        else None
                                    ),
                                )
                            )

                        if inventory_assignment is None:
                            continue
                        inventory_assignments.append(inventory_assignment)

                    if len(inventory_assignments) > 0:
                        transaction_item["inventoryDetail"] = {
                            "inventoryassignment": {
                                "items": inventory_assignments,
                                "replaceAll": True,
                            },
                            "quantity": float(qty),
                        }

                # Closed status
                if status == "Closed" and record_type in ["salesOrder"]:
                    transaction_item["isClosed"] = True

                # Receive/fulfill
                if record_type in ["itemReceipt", "itemFulfillment"]:
                    transaction_item["itemReceive"] = float(qty) > 0
                    transaction_item["orderLine"] = _item["order_line"]

                transaction_items.append(transaction_item)
                self.logger.info(f"The item ({sku}/{item.get('id')}) is added.")
            else:
                log = f"The item ({sku}) is removed since it cannot be found."
                message = message + "\n" + log if message else log
                self.logger.info(log)

        return transaction_items, message

    def get_itemfulfillment_packages(self, packages):
        """Build fulfillment packages — replaces SOAP get_itemfulfillment_packages."""
        itemfulfillment_packages = []
        for package in packages:
            itemfulfillment_package = {
                "packageDescr": package.get("package_description"),
                "packageTrackingNumber": package.get("package_tracking_number"),
                "packageWeight": package.get("package_weight"),
            }
            # Filter out None values
            itemfulfillment_package = {
                k: v for k, v in itemfulfillment_package.items() if v is not None
            }
            itemfulfillment_packages.append(itemfulfillment_package)
        return itemfulfillment_packages

    def insert_customer_deposit(self, **_customer_deposit):
        """Insert a customer deposit — replaces SOAP insert_customer_deposit."""
        if _customer_deposit["payment"] == 0:
            return

        customer_deposit = {
            "salesOrder": {"id": str(_customer_deposit["sales_order_internal_id"])},
            "customer": {"id": str(_customer_deposit["customer_internal_id"])},
            "tranDate": _customer_deposit["tran_date"].strftime(rest_datetime_format)
            if hasattr(_customer_deposit["tran_date"], "strftime")
            else _customer_deposit["tran_date"],
            "subsidiary": _customer_deposit["subsidiary"],
            "paymentMethod": _customer_deposit["payment_method"],
            "customForm": {
                "id": self.get_select_value_id(
                    _customer_deposit["custom_form"],
                    "customForm",
                    record_type="customerDeposit",
                )
            },
            "payment": _customer_deposit["payment"],
            "ccApproved": _customer_deposit["cc_approved"],
        }
        self.add("customerDeposit", customer_deposit)

    def insert_transaction_notes(self, notes, record_id):
        """Insert transaction notes — replaces SOAP insert_transaction_notes."""
        if notes is None:
            return

        for note in notes:
            if note["memo"] is None or note["memo"] == "":
                continue
            self.add(
                "note",
                {
                    "title": note["title"],
                    "note": note["memo"],
                    "transaction": {"id": str(record_id)},
                },
            )

    def insert_update_transaction(self, record_type, transaction):
        """Insert/update a transaction — replaces SOAP insert_update_transaction."""
        self.logger.info(transaction)
        transaction = self._normalize_decimals(transaction)
        payment_method = transaction.get("paymentMethod")
        notes = transaction.get("notes")
        files = transaction.get("files", [])

        # Get lookup select values
        transaction = dict(
            transaction,
            **self.get_lookup_select_values(
                transaction, record_type=record_type
            ),
        )

        # Get/create the customer
        if record_type in [
            "salesOrder",
            "estimate",
            "opportunity",
            "returnAuthorization",
            "invoice",
        ]:
            ext_customer_id = transaction.pop("extCustomerId", None)
            ns_customer_id = transaction.pop("nsCustomerId", None)
            customer = self.get_customer(ext_customer_id, ns_customer_id, transaction)
            transaction.update({"entity": {"id": str(customer.get("id"))}})

            # Use the customer's terms
            if (
                customer.get("terms")
                and transaction.get("terms") is None
                and record_type in ["salesOrder", "estimate"]
            ):
                transaction.update({"terms": customer["terms"]})

        if record_type in ["purchaseOrder"]:
            ns_vendor_id = transaction.pop("nsVendorId", None)
            vendor = self.get_record_by_variables(
                "vendor",
                **{
                    self.lookup_record_fields["vendor"]["field"]: ns_vendor_id,
                },
            )
            if vendor:
                transaction.update({"entity": {"id": str(vendor.get("id"))}})

        # Get transaction line items
        transaction_items = []
        if transaction.get("items"):
            transaction_items, message = self.get_transaction_items(
                record_type,
                transaction.pop("items"),
                pricelevel=transaction.pop("priceLevel", None),
                status=transaction.get("status"),
            )
            if message:
                transaction.update({"message": message})

            if len(transaction_items) == 0:
                # Every incoming line item was dropped by the SKU lookup.
                # Fail locally with the per-SKU detail instead of letting
                # NetSuite reject the body with the generic "You must enter
                # at least one line item" 400 (which loses the missing-SKU
                # context; observed in production 2026-12-23).
                raise Exception(
                    "All transaction line items were removed because the "
                    f"items could not be found in NetSuite: {message or 'no detail'}"
                )

            if record_type in ["binTransfer"]:
                transaction.update(
                    {
                        "inventoryList": {
                            "items": transaction_items,
                            "replaceAll": True,
                        }
                    }
                )
            else:
                transaction.update(
                    {
                        "item": {
                            "items": transaction_items,
                            "replaceAll": (
                                False
                                if record_type in ["itemReceipt", "itemFulfillment"]
                                else True
                            ),
                        }
                    }
                )

        # Fulfillment packages
        if record_type == "itemFulfillment" and transaction.get("packages"):
            itemfulfillment_packages = self.get_itemfulfillment_packages(
                transaction.pop("packages")
            )
            transaction.update(
                {
                    "packageList": {
                        "items": itemfulfillment_packages,
                        "replaceAll": True,
                    }
                }
            )

        # Billing address
        if transaction.get("billingAddress"):
            billing_address = self.get_address(
                transaction.get("billingAddress"),
                addresses=customer.get("addressBook", {}).get("items", []),
                default=(
                    "billing"
                    if self.setting.get("DEFAULT_TRANSACTION_BILLING", False)
                    else None
                ),
            )
            if billing_address:
                if billing_address.get("id"):
                    transaction.update({"billAddressList": billing_address})
                else:
                    transaction.update({"billingAddress": billing_address})

        # Shipping address
        if transaction.get("shippingAddress"):
            shipping_address = self.get_address(
                transaction.get("shippingAddress"),
                addresses=customer.get("addressBook", {}).get("items", []),
                default=(
                    "shipping"
                    if self.setting.get("DEFAULT_TRANSACTION_SHIPPING", False)
                    else None
                ),
            )
            if shipping_address:
                if shipping_address.get("id"):
                    transaction.update({"shipAddressList": shipping_address})
                else:
                    transaction.update({"shippingAddress": shipping_address})

        # Date handling
        current = datetime.now(tz=timezone(self.setting.get("TIMEZONE", "UTC")))
        if transaction.get("shipDate") is not None:
            transaction.update(
                {
                    "shipDate": (
                        current + timedelta(hours=float(transaction.get("shipDate")))
                    ).strftime(rest_datetime_format)
                }
            )

        if transaction.get("tranDate") is not None and isinstance(
            transaction.get("tranDate"), (int, float, Decimal)
        ):
            transaction.update(
                {
                    "tranDate": (
                        current + timedelta(hours=float(transaction.get("tranDate", 24)))
                    ).strftime(rest_datetime_format)
                }
            )

        # orderStatus / shipStatus — string values are used directly
        # (in REST, enum values are passed directly as strings)

        # Created From
        created_from_record = None
        created_from_record_lookup = None
        lookup_join_fields = self.lookup_join_fields.get(record_type, {})
        if lookup_join_fields.get("created_from_lookup_type", None):
            created_from_record_lookup = self.lookup_record_fields.get(
                lookup_join_fields["created_from_lookup_type"]
            )
        if transaction.get("createdFrom") and created_from_record_lookup is not None:
            created_from_record = self.get_record_by_variables(
                lookup_join_fields["created_from_lookup_type"],
                **{
                    created_from_record_lookup["field"]: transaction["createdFrom"],
                },
            )
        if transaction.get("createdFromInternalId") and lookup_join_fields.get(
            "created_from_lookup_type", None
        ):
            created_from_record = self.get_record_by_variables(
                lookup_join_fields["created_from_lookup_type"],
                **{
                    "id": transaction["createdFromInternalId"],
                },
            )

        if created_from_record:
            transaction.update(
                {
                    "createdFrom": {
                        "id": str(created_from_record.get("id")),
                        "type": lookup_join_fields["created_from_lookup_type"],
                    }
                }
            )

        # Transaction custom fields
        _custom_fields = transaction.pop("customFields", {})
        custom_fields = self.get_custom_fields(record_type, _custom_fields)
        if custom_fields:
            transaction.update(custom_fields)

        self.logger.info(transaction)

        record_lookup = self.lookup_record_fields.get(record_type)
        record_lookup_value = transaction.get(record_lookup["field"])
        if record_lookup_value is None:
            record_lookup_value = _custom_fields.get(record_lookup["field"])

        record = None
        if record_lookup_value is not None:
            record = self.get_record_by_variables(
                record_type,
                **{record_lookup["field"]: record_lookup_value},
            )

        if record:
            # Update only when the status is in the update list
            if (
                record_type not in self.transaction_update_statuses.keys()
                or transaction.get("status")
                in self.transaction_update_statuses[record_type]
            ):
                for attribute in self.transaction_update_restrict_attributes:
                    transaction.pop(attribute, None)

                if record_type in ["salesOrder"]:
                    transaction.pop("status", None)

                if transaction.get("externalId"):
                    self.upsert(
                        record_type,
                        transaction.get("externalId"),
                        transaction,
                        use_external_id=True,
                    )
                else:
                    self.update(
                        record_type,
                        record.get("id"),
                        transaction,
                        params={"replace": "item"} if record_type == "salesOrder" else None,
                    )

                # Add notes
                self.insert_transaction_notes(notes, record.get("id"))
            return self._record_tran_id(record)

        # Create a new transaction
        record_response = self.add(record_type, transaction)
        record_id = record_response.get("id") if isinstance(record_response, dict) else None
        record = self._get_record_after_create(
            record_type,
            record_id,
            lookup_field=record_lookup["field"] if record_lookup else None,
            lookup_value=record_lookup_value,
        )

        # Insert the customer deposit
        if record_type == "salesOrder" and payment_method in self.setting.get(
            "CREATE_CUSTOMER_DEPOSIT", []
        ):
            # Payment must be computed from the resolved in-memory line items:
            # the post-create read-back record can be a SuiteQL lookup row
            # (create responses sometimes carry no id) or have its item
            # sublist already expanded/replaced by _expand_subresources, so
            # the old record.get("item", {}).get("items", []) summed 0 and
            # insert_customer_deposit silently returned at payment == 0,
            # dropping the deposit without any error (observed 2026-12-24:
            # SO synced with tx_status S but no customerDeposit).
            customer_deposit = {
                "sales_order_internal_id": record.get("id"),
                "customer_internal_id": customer.get("id"),
                "tran_date": (
                    transaction["tranDate"]
                    if transaction.get("tranDate")
                    else current + timedelta(hours=24)
                ),
                "subsidiary": transaction.get("subsidiary"),
                "payment_method": transaction.get("paymentMethod"),
                "custom_form": "Standard Customer Deposit",
                "payment": (
                    sum([item.get("amount", 0) for item in transaction_items])
                    + float(transaction.get("shippingCost", 0) or 0)
                ),
                "cc_approved": True,
            }
            self.insert_customer_deposit(**customer_deposit)

        # Add notes
        self.insert_transaction_notes(notes, record.get("id"))

        # Add files
        if len(files) > 0:
            self.insert_transaction_files(files, record.get("id"), record_type)

        return self._record_tran_id(record)

    @staticmethod
    def _record_tran_id(record):
        """tranId read that works for SuiteQL lookup rows and REST record GETs.

        SuiteQL rows carry lowercase keys ("tranid"); REST record GETs carry
        camelCase ("tranId"). dict.get bypasses SoapRecord's alias-resolving
        __getitem__, so a plain record.get("tranId") on a lookup row returns
        None (observed 2026-12-23: the existing-record branch of
        insert_update_transaction returned None as tgt_id).
        """
        if record is None:
            return None
        return record.get("tranId", record.get("tranid"))

    def _get_record_after_create(
        self, record_type, record_id, attempts=5, delay=5,
        lookup_field=None, lookup_value=None,
    ):
        """Read back a freshly created record with bounded retries.

        NetSuite returns a transient 500 UNEXPECTED_ERROR when a record is
        read back immediately after creation (server-side indexing lag;
        observed 2026-12-23 on the salesOrder write path — the POST had
        succeeded but the follow-up GET 500'd). The GET is read-only and
        idempotent, so retrying is safe; failing here would mark an already
        created transaction as failed and a production retry would duplicate
        the record.

        The create response may also carry no id at all (observed
        2026-12-23: a successful salesOrder POST whose body had no "id",
        add() returned True). With lookup_field/lookup_value (the type's
        configured lookup field, e.g. custbody_pct_so_ecomso) the fresh
        record is resolved through a lookup instead of a nonsense GET of
        record id None.
        """
        if not record_id:
            if lookup_field and lookup_value is not None:
                return self.get_record_by_variables(
                    record_type, **{lookup_field: lookup_value}
                )
            raise Exception(
                f"The create of {record_type} returned no record id and no "
                "lookup field/value was provided to resolve it."
            )
        for attempt in range(1, attempts + 1):
            try:
                return self.get_record(record_type, record_id)
            except Exception:
                self.logger.exception(
                    "Read-back of created %s %s failed (attempt %s/%s)",
                    record_type,
                    record_id,
                    attempt,
                    attempts,
                )
                if attempt == attempts:
                    raise
                time.sleep(delay)

    def get_contact_roles_list(self, contacts, company_internal_id=None):
        """Build the contact roles list — replaces SOAP get_contact_roles_list."""
        contact_roles = []
        for contact in contacts:
            # Look up an existing contact
            condition = f'company anyof [{company_internal_id}] AND email is "{contact.get("email")}"'
            result = self.search("contact", condition=condition, limit=10)
            records = result.get("records", []) if result else []

            _records = list(filter(lambda x: x.get("email") == contact.get("email"), records))
            if len(_records) > 0:
                contact_roles.append(
                    {
                        "contact": {"id": str(_records[0].get("id"))},
                        "email": contact.get("email"),
                    }
                )
                continue

            # Create a new contact
            contact.update({"companyInternalId": company_internal_id})
            internal_id = self.insert_update_person("contact", contact)
            contact_roles.append(
                {
                    "contact": {"id": str(internal_id)},
                    "email": contact.get("email"),
                }
            )

        return {"contactRoles": contact_roles, "replaceAll": True}

    def get_person(self, person, contacts, internal_id):
        """Get person update data — replaces SOAP get_person."""
        for attribute in self.person_update_restrict_attributes:
            person.pop(attribute, None)

        if len(contacts) > 0:
            contact_roles_list = self.get_contact_roles_list(
                contacts,
                company_internal_id=internal_id,
            )
            person.update({"contactRolesList": contact_roles_list})

        person.update({"id": str(internal_id)})
        return person

    def insert_update_person(self, record_type, person):
        """Insert/update a person — replaces SOAP insert_update_person."""
        self.logger.info(person)

        # Get lookup select values
        person = self.get_lookup_select_values(person, record_type=record_type)

        if record_type in ["customer", "vendor"]:
            person.update({"isPerson": person.get("isPerson", True)})

        # Address book
        addressbook = []
        for address in person.pop("addresses", []):
            person_address = {
                "defaultShipping": address.pop("defaultShipping", False),
                "defaultBilling": address.pop("defaultBilling", False),
                "label": address.get("addr1"),
            }
            if record_type == "customer":
                person_address["isResidential"] = address.pop("isResidential", True)
            # Address custom fields
            addr_custom_fields = self.get_custom_fields(
                record_type,
                address.pop("customFields", {}),
                sublist="addressbookList",
            )
            person_address["addressbookAddress"] = {
                **address,
                **addr_custom_fields,
            }
            addressbook.append(person_address)

        if len(addressbook) > 0:
            person.update(
                {
                    "addressbookList": {
                        "items": addressbook,
                    }
                }
            )

        # Look up the company
        if person.get("companyInternalId"):
            record = self.get_record_by_variables(
                "customer",
                **{"id": person.pop("companyInternalId")},
            )
            if record:
                person.update({"company": {"id": str(record.get("id"))}})
        elif person.get("companyEntityId"):
            record = self.get_record_by_variables(
                "customer",
                **{"entityId": person.pop("companyEntityId")},
            )
            if record:
                person.update({"company": {"id": str(record.get("id"))}})

        # Categories
        if person.get("categories"):
            categories = []
            for category in person.pop("categories"):
                internal_id = self.get_select_value_id(
                    category, "category", record_type=record_type
                )
                categories.append({"id": str(internal_id)})
            person.update({"categoryList": {"category": categories}})

        # Contacts
        contacts = person.pop("contacts", [])

        # Person custom fields
        custom_fields = self.get_custom_fields(
            record_type, person.pop("customFields", {})
        )
        if custom_fields:
            person.update(custom_fields)

        self.logger.info(person)

        if person.get("externalId"):
            record = self.upsert(
                record_type,
                person.get("externalId"),
                person,
                use_external_id=True,
            )
            return record.get("id") if isinstance(record, dict) else person["externalId"]

        record_lookup = self.lookup_record_fields.get(record_type)
        if person.get(record_lookup["field"]):
            record = self.get_record_by_variables(
                record_type,
                **{record_lookup["field"]: person.get(record_lookup["field"])},
            )

            if record:
                person = self.get_person(person, contacts, record.get("id"))
                self.update(record_type, record.get("id"), person)
                return record.get("id")

        record = self.add(record_type, person)
        return record.get("id") if isinstance(record, dict) else None

    def insert_update_item(self, record_type, item):
        """Insert/update an item — replaces SOAP insert_update_item."""
        self.logger.info(item)

        # Default values
        item = dict(
            item,
            **{
                "itemId": item.pop("itemId"),
                "upcCode": (
                    "{:12}".format(int(eval(item.get("upcCode"))))
                    if item.get("upcCode")
                    else None
                ),
                "mpn": item.get("mpn", ""),
                "weight": item.get("weight", 0.1),
                "weightUnit": item.get("weightUnit", "lb"),
                "salesDescription": item.pop("salesDescription", "")[:4000],
                "cost": item.get("cost", "0"),
            },
        )

        # Get lookup select values
        item = self.get_lookup_select_values(item, record_type=record_type)

        # Look up subsidiaries
        if item.get("subsidiaries"):
            subsidiaries = [
                self.get_record_by_variables(
                    "subsidiary",
                    **{
                        self.lookup_record_fields["subsidiary"]["field"]: subsidiary,
                    },
                )
                for subsidiary in item.pop("subsidiaries")
            ]
            if len(subsidiaries) > 0:
                item.update(
                    {
                        "subsidiaryList": {
                            "items": [
                                {"id": str(s.get("id"))}
                                for s in subsidiaries
                                if s is not None
                            ]
                        }
                    }
                )

        # Look up vendors
        if item.get("vendorEntityIds"):
            vendors = [
                self.get_record_by_variables(
                    "vendor",
                    **{
                        self.lookup_record_fields["vendor"]["field"]: vendor_entity_id,
                    },
                )
                for vendor_entity_id in item.pop("vendorEntityIds")
            ]
            if len(vendors) > 0:
                item.update(
                    {
                        "itemVendorList": {
                            "items": [
                                {"vendor": {"id": str(v.get("id"))}}
                                for v in vendors
                                if v is not None
                            ]
                        }
                    }
                )

        # Item custom fields
        custom_fields = self.get_custom_fields(
            record_type, item.pop("customFields", {})
        )
        if custom_fields:
            item.update(custom_fields)

        # Item MSRP price
        if item.get("msrp") and item.get("msrpPriceLevel"):
            msrp_price_level = self.get_record_by_variables(
                "priceLevel", **{"name": item.pop("msrpPriceLevel")}
            )
            if msrp_price_level:
                pricing = {
                    "currency": None,
                    "priceLevel": {"id": str(msrp_price_level.get("id"))},
                    "discount": None,
                    "priceList": {
                        "price": [
                            {"value": item.pop("msrp"), "quantity": None}
                        ]
                    },
                }
                item.update({"pricingMatrix": {"pricing": [pricing]}})

        self.logger.info(item)

        if item.get("externalId"):
            record = self.upsert(
                record_type,
                item.get("externalId"),
                item,
                use_external_id=True,
            )
            return record.get("id") if isinstance(record, dict) else item["externalId"]

        record_lookup = self.lookup_record_fields.get(record_type)
        record = self.get_record_by_variables(
            record_type,
            **{record_lookup["field"]: item.get(record_lookup["field"])},
        )

        if record:
            # Filter preserved fields
            preserved_fields = self.setting["NETSUITEMAPPINGS"].get("PRESERVEDFIELDS", [])
            item = {
                k: v
                for k, v in item.items()
                if k not in preserved_fields
            }
            item.update({"id": str(record.get("id"))})
            self.update(record_type, record.get("id"), item)
            return record.get("id")

        record = self.add(record_type, item)
        return record.get("id") if isinstance(record, dict) else None

    # ======================== Search result methods ========================

    def get_sales_rep_for_persons(self, persons, **kwargs):
        """Get sales reps for persons — replaces SOAP get_sales_rep_for_persons."""
        for idx, person in enumerate(persons):
            self.logger.debug(
                f"{idx}) Processing {kwargs.get('record_type')} to fetch sales_rep "
                f"for {person.get('id')} at {time.strftime('%X')}."
            )
            if person.get("salesRep"):
                sales_rep = self.get_record(
                    "employee", person["salesRep"].get("id") if isinstance(person["salesRep"], dict) else person["salesRep"]
                )
                person["salesRep"] = sales_rep

    def get_persons(self, record_type, records, **kwargs):
        """Get persons — replaces SOAP get_persons."""
        limit = int(kwargs.get("limit", 1000))
        persons = []
        records = sorted(records, key=lambda x: x["lastModifiedDate"], reverse=True)
        while len(records):
            if (
                len(persons) >= limit
                and persons[len(persons) - 1]["lastModifiedDate"]
                != records[len(records) - 1]["lastModifiedDate"]
            ):
                break
            record = records.pop()
            persons.append(record)

        # Get sales reps
        if record_type == "customer":
            self.dispatch_async_worker(
                self.get_sales_rep_for_persons,
                persons,
                **{"record_type": record_type},
            )
        return persons

    @search_result_decorator()
    def get_person_result(self, record_type, **kwargs):
        """Get person search results — replaces SOAP get_person_result."""
        record_lookup = self.lookup_record_fields.get(record_type)
        # In REST, record_type is used directly; no search_data_type conversion is needed
        rest_record_type = record_type

        if kwargs.get("search_id") and kwargs.get("page_index"):
            # REST pagination is done by replaying the cached search context (original conditions preserved)
            limit = kwargs.get("limit", 1000)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], limit
            )

        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")
        subsidiary = kwargs.get("subsidiary")
        custom_fields = kwargs.get("custom_fields")
        use_default_date_field = kwargs.get("use_default_date_field", True)

        conditions = []

        if kwargs.get("internal_ids"):
            ids = [str(i) for i in kwargs.get("internal_ids")[:1000]]
            conditions.append(f'id anyof [{", ".join(ids)}]')
        else:
            assert cut_date and end_date, "cut_date and end_date are required!!!"
            begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
            end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")

            date_field = "lastModifiedDate" if use_default_date_field else None
            if date_field:
                conditions.append(
                    f'{date_field} within ('
                    f'"{begin.strftime(rest_datetime_format)}", '
                    f'"{end.strftime(rest_datetime_format)}")'
                )

            self.logger.info(f"Begin: {begin.strftime('%Y-%m-%dT%H:%M:%S%z')}")
            self.logger.info(f"End: {end.strftime('%Y-%m-%dT%H:%M:%S%z')}")

        if subsidiary:
            record = self.get_record_by_variables(
                "subsidiary",
                **{
                    self.lookup_record_fields["subsidiary"]["field"]: subsidiary,
                },
            )
            if record:
                conditions.append(
                    self._subsidiary_filter_subquery(record_type, record.get("id"))
                )

        if custom_fields:
            cf_condition = self.get_search_custom_fields(custom_fields, record_type)
            if cf_condition:
                conditions.append(cf_condition)

        condition = " AND ".join(conditions) if conditions else None

        if kwargs.get("async", False):
            return self.async_search(rest_record_type, condition=condition)

        return self.search(rest_record_type, condition=condition)

    def get_inventory_numbers(self, **kwargs):
        """Get inventory numbers — replaces SOAP get_inventory_numbers."""
        record_type = "inventoryNumber"

        if kwargs.get("item_internal_id"):
            condition = f'item anyof [{kwargs.get("item_internal_id")}]'
            result = self.search(record_type, condition=condition, limit=1000)
            return result["records"] if result["total_records"] > 0 else None

        elif kwargs.get("inventory_number"):
            condition = f'inventorynumber is "{kwargs.get("inventory_number")}"'
            result = self.search(record_type, condition=condition, limit=1000)
            return result["records"] if result["total_records"] > 0 else None

        elif kwargs.get("internal_ids"):
            ids = [str(i) for i in kwargs.get("internal_ids")]
            condition = f'id anyof [{", ".join(ids)}]'
            result = self.search(record_type, condition=condition, limit=1000)
            return result["records"] if result["total_records"] > 0 else None

        else:
            raise Exception("Miss variables!!!")

    def get_custom_field_values_by_ids(
        self, record_type, internal_ids, field_script_id
    ):
        """
        Batch-fetch a custom field's values by record internal ids via SuiteQL.

        REST Record API (2026.1) does not return customFieldList for some record
        types (e.g. inventoryNumber — neither list search nor single GET), so
        custom fields are queried as SuiteQL columns instead.
        Returns a list of non-null values (order not guaranteed).
        """
        ids = [str(i) for i in internal_ids]
        values = []
        for i in range(0, len(ids), 500):
            batch = ids[i : i + 500]
            suiteql = (
                f"SELECT id, {field_script_id} FROM {record_type} "
                f"WHERE id IN ({', '.join(batch)})"
            )
            result = self.execute_suiteql(suiteql)
            if not result or not result.get("items"):
                continue
            values.extend(
                [
                    row[field_script_id]
                    for row in result["items"]
                    if row.get(field_script_id) is not None
                ]
            )
        return values

    def get_last_qty_available_change_for_items(self, records, **kwargs):
        """Get last quantity available change for items — replaces SOAP get_last_qty_available_change_for_items."""
        # Query via SuiteQL
        ids = [str(r.get("id") if isinstance(r, dict) else r.internalId) for r in records]
        for i in range(0, len(ids), 500):
            batch_ids = ids[i : i + 500]
            # The item table has no lastQuantityAvailableChange column in
            # SuiteQL (verified 2026-12-10); fall back to lastmodifieddate as
            # the qty-change watermark (superset: any modification qualifies).
            # SuiteQL result keys are always all-lowercase — read lowercase.
            suiteql = (
                f"SELECT id, itemid, lastmodifieddate "
                f"FROM item WHERE id IN ({','.join(batch_ids)})"
            )
            result = self.execute_suiteql(suiteql)
            if result and result.get("items"):
                for row in result["items"]:
                    _rows = list(
                        filter(
                            lambda r: str(r.get("id") if isinstance(r, dict) else r.internalId)
                            == str(row.get("id")),
                            records,
                        )
                    )
                    if len(_rows) > 0:
                        _rows[0]["lastModifiedDate"] = row.get("lastmodifieddate")

    def get_last_qty_available_change(self, item_id):
        """Get last quantity available change for a single item — replaces SOAP get_last_qty_available_change."""
        # No lastQuantityAvailableChange column in SuiteQL; fall back to
        # lastmodifieddate (see get_last_qty_available_change_for_items).
        # item_id is the record internal id, consistent with _for_items.
        suiteql = f"SELECT lastmodifieddate FROM item WHERE id = {int(item_id)}"
        result = self.execute_suiteql(suiteql)
        if result and result.get("items") and len(result["items"]) > 0:
            return result["items"][0].get("lastmodifieddate")
        return None

    def _inventory_assignment_rows(self, rows):
        """Reshape inventoryAssignment SuiteQL rows into the inventoryDetailJoin
        shape consumed by get_values_for_inventory_detail."""
        return [
            {
                "inventoryDetailJoin": {
                    "binNumber": {"id": row.get("bin")} if row.get("bin") else None,
                    "inventoryNumber": (
                        {"id": row.get("inventorynumber")}
                        if row.get("inventorynumber")
                        else None
                    ),
                    "quantity": row.get("quantity"),
                    "status": row.get("inventorystatus"),
                }
            }
            for row in rows
        ]

    def get_inventory_detail_by_transaction(self, record_type, internal_id):
        """Get inventory detail by transaction — replaces SOAP get_inventory_detail_by_transaction."""
        # SuiteQL: inventoryDetailJoin is a SOAP search join and does not exist
        # as a table (verified 2026-12-10); the inventoryAssignment table holds
        # the same data keyed by transaction / transactionline.
        suiteql = (
            f"SELECT bin, inventorynumber, quantity, inventorystatus "
            f"FROM inventoryAssignment WHERE transaction = {int(internal_id)}"
        )
        result = self.execute_suiteql(suiteql)
        if result and result.get("items"):
            return self.get_values_for_inventory_detail(
                self._inventory_assignment_rows(result["items"])
            )
        return []

    def get_inventory_detail(self, internal_id, use_bin_number=False):
        """Get inventory detail — replaces SOAP get_inventory_detail."""
        column = "bin" if use_bin_number else "inventorynumber"
        suiteql = (
            f"SELECT bin, inventorynumber, quantity, inventorystatus "
            f"FROM inventoryAssignment WHERE {column} = {int(internal_id)}"
        )
        result = self.execute_suiteql(suiteql)
        if result and result.get("items"):
            return self.get_values_for_inventory_detail(
                self._inventory_assignment_rows(result["items"])
            )
        return []

    def get_values_for_inventory_detail(self, rows):
        """Extract inventory detail values — replaces SOAP get_values_for_inventory_detail."""
        entities = []
        for row in rows:
            entity = {}
            inventory_detail = row.get("inventoryDetailJoin", row)
            if inventory_detail is None:
                continue

            for key in ("binNumber", "inventoryNumber", "quantity", "status"):
                entity[key] = None
                val = inventory_detail.get(key) if isinstance(inventory_detail, dict) else None
                if val is not None:
                    entity[key] = val
                    if key == "binNumber":
                        entity[key] = self.get_record("bin", val.get("id") if isinstance(val, dict) else val)
                    if key == "inventoryNumber":
                        entity[key] = self.get_record(
                            "inventoryNumber",
                            val.get("id") if isinstance(val, dict) else val,
                        )
                    if key == "status":
                        entity[key] = self.get_select_value_id(
                            val.get("id") if isinstance(val, dict) else val,
                            "inventoryStatus",
                        )
            entities.append(entity)
        return entities

    def get_inventory_numbers_for_items(self, items, **kwargs):
        """Get inventory numbers for items — replaces SOAP get_inventory_numbers_for_items."""
        for idx, item in enumerate(items):
            item_id = item.get("id") if isinstance(item, dict) else item.internalId
            self.logger.debug(
                f"{idx}) Processing {kwargs.get('record_type')} to fetch inventory_numbers "
                f"for {item_id} at {time.strftime('%X')}."
            )
            item["inventoryNumbers"] = self.get_inventory_numbers(
                **{"item_internal_id": item_id}
            )

    def get_items(self, record_type, records, **kwargs):
        """Get items — replaces SOAP get_items."""
        last_qty_available_change = kwargs.get("last_qty_available_change", True)
        limit = int(kwargs.get("limit", 1000))

        # Update last_modified_date to last_qty_available_change
        if (
            record_type in ["inventory", "inventoryLot"]
            and last_qty_available_change
            and len(records) > 0
        ):
            self.dispatch_async_worker(
                self.get_last_qty_available_change_for_items,
                records,
                **{"record_type": record_type},
            )

        items = []
        records = sorted(records, key=lambda x: x["lastModifiedDate"], reverse=True)
        while len(records) > 0:
            if (
                len(items) >= limit
                and items[len(items) - 1]["lastModifiedDate"]
                != records[len(records) - 1]["lastModifiedDate"]
            ):
                break
            record = records.pop()
            items.append(record)

        # Get inventory numbers
        if record_type == "inventoryLot":
            self.dispatch_async_worker(
                self.get_inventory_numbers_for_items,
                items,
                **{"record_type": record_type},
            )
        return items

    @search_result_decorator()
    def get_item_result(self, record_type, **kwargs):
        """Get item search results — replaces SOAP get_item_result."""
        if kwargs.get("search_id") and kwargs.get("page_index"):
            # REST pagination is done by replaying the cached search context (original conditions preserved)
            limit = kwargs.get("limit", 1000)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], limit
            )

        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")
        item_types = kwargs.get(
            "item_types",
            [
                "inventoryItem",
                "lotNumberedInventoryItem",
                "nonInventoryItem",
                "nonInventoryResaleItem",
            ],
        )
        vendor_name = kwargs.get("vendor_name")
        subsidiary = kwargs.get("subsidiary")
        active_only = kwargs.get("active_only", False)
        last_qty_available_change = kwargs.get("last_qty_available_change", True)
        custom_fields = kwargs.get("custom_fields")

        conditions = []

        # item type filter
        type_list = ", ".join([f'"{t}"' for t in item_types])
        conditions.append(f"type anyof [{type_list}]")

        if kwargs.get("internal_ids"):
            ids = [str(i) for i in kwargs.get("internal_ids")[:1000]]
            conditions.append(f'id anyof [{", ".join(ids)}]')
        else:
            assert cut_date and end_date, "cut_date and end_date are required!!!"
            begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
            end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")

            # The item table has no lastQuantityAvailableChange column in
            # SuiteQL (verified 2026-12-10); lastmodifieddate is the only
            # incremental watermark for item/inventory sync as well.
            date_field = "lastModifiedDate"
            conditions.append(
                f'{date_field} within ('
                f'"{begin.strftime(rest_datetime_format)}", '
                f'"{end.strftime(rest_datetime_format)}")'
            )

            self.logger.info(f"Begin: {begin.strftime('%Y-%m-%dT%H:%M:%S%z')}")
            self.logger.info(f"End: {end.strftime('%Y-%m-%dT%H:%M:%S%z')}")

        if vendor_name:
            conditions.append(f'vendorname is "{vendor_name}"')

        if subsidiary:
            record = self.get_record_by_variables(
                "subsidiary",
                **{
                    self.lookup_record_fields["subsidiary"]["field"]: subsidiary,
                },
            )
            if record:
                conditions.append(
                    self._subsidiary_filter_subquery(
                        record_type, record.get("id"), table="item"
                    )
                )

        if active_only:
            conditions.append("isInactive is false")

        if custom_fields:
            cf_condition = self.get_search_custom_fields(custom_fields, item_types[0])
            if cf_condition:
                conditions.append(cf_condition)

        condition = " AND ".join(conditions)

        if kwargs.get("async", False):
            return self.async_search("item", condition=condition)

        return self.search("item", condition=condition)

    def get_transactions_by_created_from(self, record_type, **kwargs):
        """Find transactions by createdFrom — replaces SOAP get_transactions_by_created_from.

        REST limitation (verified 2026-12-10): the createdfrom column is not
        exposed by SuiteQL on the transaction table (even table-aliased access
        returns a 500), so the SOAP-era created-from join cannot be reproduced;
        the caller's join_entity enrichment degrades to "no related records".
        """
        return []

    def join_entity(self, entity_type, record, value, entities):
        """Join entity fields — replaces SOAP join_entity."""
        record[entity_type] = []
        for entity in entities:
            line = {"customFieldList": {"customField": []}}
            for field in value["base"]:
                cols = field.split("|")
                if cols[0] == "@":
                    custom_fields = list(
                        filter(
                            lambda i: i.get("scriptId") == cols[1],
                            entity.get("customFieldList", {}).get("customField", []),
                        )
                    )
                    line["customFieldList"]["customField"].extend(custom_fields)
                    continue
                line[cols[0]] = entity.get(cols[1])
            record[entity_type].append(line)

        # Process line items
        items = record.get("itemList", {}).get("item", []) if isinstance(record.get("itemList"), dict) else []
        for item in items:
            for entity in entities:
                entity_items = entity.get("itemList", {}).get("item", []) if isinstance(entity.get("itemList"), dict) else []
                x = list(
                    filter(
                        lambda t: (
                            t.get("item", {}).get("id") == item.get("item", {}).get("id")
                            if isinstance(t.get("item"), dict)
                            else t.get("item", {}).get("internalId") == item.get("item", {}).get("internalId")
                        ),
                        entity_items,
                    )
                )
                if len(x) > 0:
                    for field in value["lines"]:
                        cols = field.split("|")
                        if cols[0] == "@":
                            customFields = list(
                                filter(
                                    lambda i: i.get("scriptId") == cols[1],
                                    x[0].get("customFieldList", {}).get("customField", []),
                                )
                            )
                            item.setdefault("customFieldList", {}).setdefault("customField", []).extend(customFields)
                            continue
                        item[cols[0]] = x[0].get(cols[1])

    def get_line_items(self, internal_ids):
        """Get line items — replaces SOAP get_line_items."""
        records = []
        # NSQL anyof is limited to 1000 values; process in batches
        for i in range(0, len(internal_ids), 500):
            ids = []
            for ref in internal_ids[i : i + 500]:
                if isinstance(ref, dict):
                    ids.append(str(ref.get("internalId", ref.get("id", ""))))
                else:
                    ids.append(str(ref))
            condition = f'id anyof [{", ".join(ids)}]'
            result = self.search("item", condition=condition, limit=1000)
            if result["total_records"] > 0:
                records.extend(result["records"])

        return {str(record.get("id")): record for record in records}

    def update_line_items(self, record):
        """Update line items — replaces SOAP update_line_items."""
        internal_ids = []
        items = record.get("itemList", {}).get("item", [])
        for item in items:
            item_ref = item.get("item", {})
            internal_id = item_ref.get("id") if isinstance(item_ref, dict) else item_ref
            if internal_id:
                internal_ids.append({"internalId": internal_id})

        line_items = self.get_line_items(internal_ids)
        for item in items:
            item_ref = item.get("item", {})
            internal_id = str(item_ref.get("id") if isinstance(item_ref, dict) else item_ref)
            if internal_id not in line_items:
                continue

            line_item = line_items[internal_id]
            if "locationsList" in line_item:
                item["item"]["locationsList"] = line_item["locationsList"]
            if "itemVendorList" in line_item:
                item["item"]["itemVendorList"] = line_item["itemVendorList"]
            if "pricingMatrix" in line_item:
                item["item"]["pricingMatrix"] = line_item["pricingMatrix"]

    def get_additional_data_for_transactions(self, transactions, **kwargs):
        """Get additional data for transactions — replaces SOAP get_additional_data_for_transactions."""
        record_type = kwargs.get("record_type")

        for idx, transaction in enumerate(transactions):
            trans_id = transaction.get("id") if isinstance(transaction, dict) else transaction.internalId
            self.logger.debug(
                f"{idx}) Processing {record_type} for {trans_id} at {time.strftime('%X')}."
            )

            # Inventory detail
            if record_type in self.inventory_detail_record_types:
                self.logger.debug(
                    f"{idx}) Processing {record_type} to fetch inventory_detail for {trans_id} at {time.strftime('%X')}."
                )
                full_record = self.get_record(record_type, trans_id)
                if full_record:
                    if record_type in ["inventoryTransfer", "inventoryAdjustment"]:
                        if isinstance(transaction, dict):
                            transaction["inventoryList"] = full_record.get("inventoryList")
                        else:
                            transaction.inventoryList = full_record.get("inventoryList")
                    else:
                        if isinstance(transaction, dict):
                            transaction["itemList"] = full_record.get("itemList")
                        else:
                            transaction.itemList = full_record.get("itemList")

            # Line item detail
            if record_type in self.item_detail_record_types:
                self.logger.debug(
                    f"{idx}) Processing {record_type} to fetch item_detail for {trans_id} at {time.strftime('%X')}."
                )
                self.update_line_items(transaction)

            # Join fields
            for entity_type, value in self.lookup_join_fields.items():
                self.logger.debug(
                    f"{idx}) Processing {record_type} to fetch {entity_type} join field for {trans_id} at {time.strftime('%X')}."
                )
                if record_type not in value.get("created_from_types", []):
                    continue

                try:
                    entities = self.get_transactions_by_created_from(
                        entity_type,
                        **{
                            "created_from_internal_id": trans_id,
                            "created_from_type": record_type,
                        },
                    )
                    if entities:
                        self.join_entity(entity_type, transaction, value, entities)
                except Exception:
                    self.logger.exception(
                        f"{idx}) Failed {entity_type} join field for {trans_id} at {time.strftime('%X')}."
                    )

            # Notes
            try:
                if isinstance(transaction, dict):
                    transaction["noteList"] = self.get_transaction_notes(trans_id, record_type)
                else:
                    transaction.noteList = self.get_transaction_notes(trans_id, record_type)
            except Exception:
                self.logger.exception(
                    f"{idx}) Failed note_list for {trans_id} at {time.strftime('%X')}."
                )

    def get_transactions(self, record_type, records, **kwargs):
        """Get transactions — replaces SOAP get_transactions."""
        limit = int(kwargs.get("limit", 1000))
        transactions = []
        records = sorted(records, key=lambda x: x["lastModifiedDate"], reverse=True)
        while len(records):
            if (
                len(transactions) >= limit
                and transactions[len(transactions) - 1]["lastModifiedDate"]
                != records[len(records) - 1]["lastModifiedDate"]
            ):
                break
            record = records.pop()
            transactions.append(record)

        # Get additional data
        self.dispatch_async_worker(
            self.get_additional_data_for_transactions,
            transactions,
            **{"record_type": record_type},
        )
        return transactions

    @search_result_decorator()
    def get_transaction_result(self, record_type, **kwargs):
        """Get transaction search results — replaces SOAP get_transaction_result."""
        if kwargs.get("search_id") and kwargs.get("page_index"):
            # REST pagination is done by replaying the cached search context (original conditions preserved)
            limit = kwargs.get("limit", 1000)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], limit
            )

        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")
        vendor_id = kwargs.get("vendor_id")
        subsidiary = kwargs.get("subsidiary")

        conditions = [f'type anyof ["{record_type}"]']

        if kwargs.get("internal_ids"):
            ids = [str(i) for i in kwargs.get("internal_ids")[:1000]]
            conditions.append(f'id anyof [{", ".join(ids)}]')
        else:
            assert cut_date and end_date, "cut_date and end_date are required!!!"
            begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
            end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")
            conditions.append(
                f'lastModifiedDate within ('
                f'"{begin.strftime(rest_datetime_format)}", '
                f'"{end.strftime(rest_datetime_format)}")'
            )
            self.logger.info(f"Begin: {begin.strftime('%Y-%m-%dT%H:%M:%S%z')}")
            self.logger.info(f"End: {end.strftime('%Y-%m-%dT%H:%M:%S%z')}")

        if vendor_id:
            conditions.append(f'entity anyof [{vendor_id}]')

        if subsidiary:
            record = self.get_record_by_variables(
                "subsidiary",
                **{
                    self.lookup_record_fields["subsidiary"]["field"]: subsidiary,
                },
            )
            if record:
                conditions.append(
                    self._subsidiary_filter_subquery(
                        record_type, record.get("id"), table="transaction"
                    )
                )

        condition = " AND ".join(conditions)

        if kwargs.get("async", False):
            return self.async_search("transaction", condition=condition)

        return self.search("transaction", condition=condition)

    def get_files(self, internal_ids):
        """Get files — replaces SOAP get_files. The REST url field is a relative path; prepend the domain."""
        ids = [str(i) for i in internal_ids]
        records = []
        for i in range(0, len(ids), 500):
            batch = ids[i : i + 500]
            condition = f'id anyof [{", ".join(batch)}]'
            result = self.search("file", condition=condition, limit=1000)
            if result["total_records"] > 0:
                for row in result["records"]:
                    url = row.get("url")
                    # REST returns a relative path like /core/media/media.nl?...;
                    # upstream consumers (e.g. HubSpot COA links) need the full URL
                    if url and url.startswith("/"):
                        row["url"] = f"{self.rest_services.split('/services')[0]}{url}"
                    records.append(row)
        return records if records else None

    def insert_transaction_files(self, files, record_id, record_type):
        """Insert transaction files — replaces SOAP insert_transaction_files."""
        if len(files) == 0:
            return

        for file in files:
            if file["content"] is None or file["content"] == "":
                continue

            # Create the file record
            file_record = {
                "name": file["name"],
                "attachFrom": "_web",
                "content": file["content"],
                "folder": {"id": str(file["folder_internal_id"])},
                "isOnline": True,
            }
            ns_file = self.add("file", file_record)
            file_id = ns_file.get("id") if isinstance(ns_file, dict) else None
            if file_id:
                self.attach_record(file_id, "file", record_id, record_type)

    def attach_record(
        self, attach_internal_id, attach_type, attach_to_internal_id, attach_to_type
    ):
        """Attach a record — replaces SOAP attach_record."""
        # REST has no direct attach operation; implemented by updating the target record
        record = {}
        if attach_type == "file":
            # File attachment is usually done by updating the sublist
            record.update({"file": {"id": str(attach_internal_id)}})
        self.update(attach_to_type, attach_to_internal_id, record)
        return True

    def get_transaction_notes(self, internal_id, record_type):
        """Get transaction notes — replaces SOAP get_transaction_notes.

        REST limitation (verified 2026-12-10): the note table only exposes
        folder/id/links in SuiteQL — the transaction/type columns required to
        scope notes to a record cannot be queried, so the SOAP-era note list
        retrieval is unavailable and returns None.
        """
        return None

    def advance_search(self, entity_type, saved_search_id, **kwargs):
        """
        Advanced search — replaces SOAP advance_search.
        Official saved search endpoint (singular): GET /query/v1/savedsearch/{savedSearchId}/result.
        """
        if kwargs.get("search_id") and kwargs.get("page_index"):
            limit = kwargs.get("limit", 1000)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], limit
            )

        conditions = []

        # Date filter
        if kwargs.get("cut_date") and kwargs.get("end_date"):
            begin = datetime.strptime(kwargs.get("cut_date"), "%Y-%m-%dT%H:%M:%S%z")
            end = datetime.strptime(kwargs.get("end_date"), "%Y-%m-%dT%H:%M:%S%z")
            conditions.append(
                f'lastModifiedDate within ('
                f'"{begin.strftime(rest_datetime_format)}", '
                f'"{end.strftime(rest_datetime_format)}")'
            )

        # Type filter
        if kwargs.get("data_type"):
            conditions.append(f'type anyof ["{kwargs.get("data_type")}"]')

        condition = " AND ".join(conditions) if conditions else None

        if kwargs.get("async", False):
            headers = {"Prefer": "respond-async"}
            response = requests.get(
                f"{self.rest_services}/query/v1/savedsearch/{saved_search_id}/result",
                auth=self.auth,
                params={"q": condition} if condition else {},
                headers=headers,
            )
            if response.status_code == 202:
                result = json.loads(response.text) if response.text else {}
                # Official: the jobId of a 202 is in the Location response header (.../async/v1/job/<id>)
                location = (response.headers or {}).get("Location", "")
                job_id = (
                    location.rstrip("/").rsplit("/", 1)[-1]
                    if location
                    else result.get("jobId")
                )
                return {
                    "job_id": job_id,
                    "status": result.get("status", "pending"),
                    "percent_completed": result.get("percentCompleted", 0),
                    "est_remaining_duration": result.get("estRemainingDuration"),
                }

        result = self._saved_search_request(
            saved_search_id, condition=condition, limit=kwargs.get("limit")
        )
        # Register the search context for search_id + page_index paginated continuation (original conditions preserved)
        result["search_id"] = self._cache_search_context(
            {"saved_search_id": saved_search_id, "condition": condition}
        )
        return result

    def _saved_search_request(
        self, saved_search_id, condition=None, limit=None, offset=None
    ):
        """Execute a saved search — GET /query/v1/savedsearch/{savedSearchId}/result."""
        params = {}
        if condition:
            params["q"] = condition
        if limit:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        response = requests.get(
            f"{self.rest_services}/query/v1/savedsearch/{saved_search_id}/result",
            auth=self.auth,
            params=params,
        )
        if response.status_code == 200:
            result = json.loads(response.text)
            total = result.get(
                "total",
                result.get(
                    "totalResults", result.get("count", len(result.get("items", [])))
                ),
            )
            return {
                "total_records": total,
                "total_pages": math.ceil(total / limit) if limit else 1,
                "page_index": (offset // limit) if (limit and offset) else 0,
                "records": result.get("items", result.get("rows", [])),
            }
        self.logger.error(response.content)
        raise Exception(response.content)

    def get_deleted_records(self, record_type, **kwargs):
        """Get deleted records — replaces SOAP get_deleted_records (scriptid filter + recordid column)."""
        script_id = kwargs.get("script_id")
        page_index = int(kwargs.get("page_index", 1))
        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")

        assert cut_date and end_date, "cut_date and end_date are required!!!"
        begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
        end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")

        suiteql = (
            f"SELECT recordid AS id, type, deleteddate, scriptid "
            f"FROM DeletedRecord "
            f"WHERE deleteddate BETWEEN "
            f"TO_DATE('{begin.strftime('%Y-%m-%d %H:%M:%S')}', 'YYYY-MM-DD HH24:MI:SS') "
            f"AND TO_DATE('{end.strftime('%Y-%m-%d %H:%M:%S')}', 'YYYY-MM-DD HH24:MI:SS') "
            f"AND scriptid = '{record_type.lower()}'"
        )
        if script_id:
            suiteql += f" AND scriptid = '{script_id}'"

        limit = 1000
        offset = (page_index - 1) * limit
        result = self.execute_suiteql(suiteql, limit=limit, offset=offset)

        if result and result.get("items"):
            total = len(result["items"])
            return {
                "total_records": total,
                "total_pages": math.ceil(total / limit),
                "page_index": page_index,
                "page_size": limit,
                "records": result["items"],
            }
        return None

    @search_result_decorator()
    def get_file_result_by_folder(self, folder_internal_id, **kwargs):
        """Get file results by folder — replaces SOAP get_file_result_by_folder."""
        if kwargs.get("search_id") and kwargs.get("page_index"):
            limit = kwargs.get("limit", 1000)
            return self._continue_search(
                kwargs["search_id"], kwargs["page_index"], limit
            )

        cut_date = kwargs.get("cut_date")
        end_date = kwargs.get("end_date")

        conditions = [f'folder anyof [{folder_internal_id}]']

        if cut_date or end_date:
            assert cut_date and end_date, "cut_date and end_date are required!!!"
            begin = datetime.strptime(cut_date, "%Y-%m-%dT%H:%M:%S%z")
            end = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")
            conditions.append(
                f'modified within ('
                f'"{begin.strftime(rest_datetime_format)}", '
                f'"{end.strftime(rest_datetime_format)}")'
            )

        condition = " AND ".join(conditions)

        if kwargs.get("async", False):
            return self.async_search("file", condition=condition)

        return self.search("file", condition=condition)
