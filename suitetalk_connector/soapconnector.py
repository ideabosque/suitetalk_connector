#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
SOAPConnector — a SOAP-compatible shell around SOAPRESTConnector.

The original SOAP (zeep/WSDL) implementation has been backed up in
soapconnector_backup.py (class name SoapConnectorBackup).
This file keeps the SOAPConnector class name for compatibility with existing
imports (e.g. datawald_nsagency: from suitetalk_connector import SOAPConnector);
all functionality is provided by SOAPRESTConnector (NetSuite REST API v1).

SOAP shape compatibility layer (this is the single place where SOAP-era
business code keeps working on top of the REST backend):

- SoapRecord / SoapList / SoapStr: dict/list/str subclasses returned by
  record-reading methods. They preserve the full REST dict interface while
  emulating zeep attribute access over the REST payload, e.g.
    record.internalId                              -> record["id"]
    record.entityStatus.name                       -> ["entityStatus"]["refName"]
    fulfillment.itemList.item                      -> ["item"] (wrapper view)
    detail.inventoryAssignmentList.
        inventoryAssignment                        -> ["inventoryAssignment"]
    custom_field.value.internalId                  -> value string itself
    record.customFieldList["customField"]          -> synthesized from cust* cols
  Missing attributes resolve to None (zeep nil semantics), so
  `x is not None` / hasattr-style checks keep working. camelCase date keys
  (createdDate / lastModifiedDate / dateCreated) resolve to parsed
  timezone-aware datetime objects, as the datawald pipelines call
  .astimezone(...) on them.

- get_data_type("ns21:PurchaseOrder") returns a SOAP-shape factory so legacy
  code can still build record objects; update(<soap object>) converts the
  object back into a REST PATCH body (record type derived from the type name,
  record id from internalId).

- _sanitize_transaction_body / add / update / upsert keep txmap legacy keys
  (notes / files / paymentMethod / customer fields / createdFrom leftovers)
  out of transaction REST bodies while the side effects in
  SOAPRESTConnector.insert_update_transaction still run on the original dict.

Usage notes:
- For NETSUITEMAPPINGS, the REST-style configuration is recommended
  (netsuitemappings.json, without keys such as *_data_type /
  search_data_type; passing a SOAP-style superset configuration also
  works, and extra keys are ignored).
- Plain REST-style dict usage remains fully supported (SoapRecord IS a dict).
"""
from __future__ import print_function

__author__ = "bibow"

from datetime import datetime

from .restconnector import RESTConnector

# Sentinel: resolution failed (raised as KeyError for dict-style access)
_RAISED = object()


class SoapStr(str):
    """str that also answers SOAP-style reference attribute access.

    e.g. custom_field.value.internalId — in REST the custom field value is a
    plain string; wrapping it lets `.internalId` return the string itself.
    """

    def __getattr__(self, name):
        if name == "internalId":
            return str(self)
        return None


class SoapList(list):
    """list subclass whose items are recursively wrapped."""

    def __init__(self, items=()):
        super().__init__(_wrap(item) for item in items)


def _wrap(value):
    """Recursively wrap REST payloads into SOAP-shape views."""
    if isinstance(value, (SoapRecord, SoapList, SoapStr)):
        return value
    if isinstance(value, dict):
        return SoapRecord(value)
    if isinstance(value, list):
        return SoapList(value)
    if isinstance(value, str):
        return SoapStr(value)
    return value


class SoapRecord(dict):
    """dict subclass emulating zeep attribute access over REST record data.

    Resolution order for a missing key/attribute:
    1. exact key (dates parsed to datetime, values wrapped);
    2. camelCase date keys from their lowercase SuiteQL columns
       (dateCreated also falls back to createddate and vice versa);
    3. SOAP wrapper-name views (itemList -> {"item": [...]} so that
       fulfillment.itemList.item chains like zeep);
    4. SOAP-name aliases (internalId -> id, entityStatus.name -> refName);
    5. lowercase fallback of the requested key (itemId -> itemid, ...);
    6. customFieldList synthesized from cust* columns (zeep CustomFieldList
       shape: {"customField": [{"scriptId", "value"}]}), or None when the
       record has no non-null custom columns.
    """

    # SOAP wrapper element -> REST sublist key (returned as a wrapper view)
    _WRAPPER_ALIASES = {
        "itemList": "item",
        "inventoryAssignmentList": "inventoryAssignment",
    }
    # SOAP-era name -> candidate REST keys
    _ALIASES = {
        "internalId": ("id", "internalid"),
        "name": ("refName",),
    }
    # camelCase date keys that must resolve to datetime objects (pipelines
    # call .astimezone on them) -> candidate lowercase SuiteQL columns
    _DATE_ALIASES = {
        "createdDate": ("createddate", "datecreated"),
        "dateCreated": ("datecreated", "createddate"),
        "lastModifiedDate": ("lastmodifieddate",),
        "lastModified": ("lastmodified",),
        "created": ("created",),
    }

    @staticmethod
    def _parse_datetime(value):
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            return None
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        # SuiteQL alias strings may carry a colon-less UTC offset ("+0000"),
        # which datetime.fromisoformat (Python 3.8) rejects; normalize it.
        import re

        text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass
        for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    def _resolve(self, key):
        if key in self:
            value = self[key]
            if key in self._DATE_ALIASES:
                parsed = self._parse_datetime(value)
                return parsed if parsed is not None else value
            return _wrap(value)

        for candidate in self._DATE_ALIASES.get(key, ()):
            if candidate in self:
                parsed = self._parse_datetime(self[candidate])
                return parsed if parsed is not None else self[candidate]

        rest_key = self._WRAPPER_ALIASES.get(key)
        if rest_key is not None and rest_key in self:
            # Wrapper view so the zeep chain itemList.item keeps working
            return SoapRecord({rest_key: _wrap(self[rest_key])})

        for candidate in self._ALIASES.get(key, ()):
            if candidate in self:
                return _wrap(self[candidate])

        lower = key.lower()
        if lower != key and lower in self:
            return _wrap(self[lower])

        if key == "customFieldList":
            entries = [
                {"scriptId": field, "value": _wrap(value)}
                for field, value in self.items()
                if field.startswith("cust") and value is not None
            ]
            if entries:
                return SoapRecord({"customField": SoapList(entries)})
            return None

        return _RAISED

    def __getitem__(self, key):
        # dict.__getitem__ on an existing key bypasses __missing__; the
        # search boundary stores camelCase date alias strings, so parse them
        # here to keep dict-style reads consistent with attribute reads.
        value = dict.__getitem__(self, key)
        if key in self._DATE_ALIASES:
            parsed = self._parse_datetime(value)
            return parsed if parsed is not None else value
        return value

    def __missing__(self, key):
        value = self._resolve(key)
        if value is _RAISED:
            raise KeyError(key)
        return value

    def __getattr__(self, name):
        # Only called when normal attribute lookup fails, i.e. the key is not
        # present in the dict; emulate zeep nil semantics by returning None.
        value = self._resolve(name)
        if value is _RAISED:
            return None
        return value

    def copy(self):
        return SoapRecord(dict(self))


class _SoapTypeFactory(object):
    """Factory emulating zeep type construction for legacy get_data_type users.

    Instances remember the record type name derived from the SOAP type name so
    SOAPConnector.update can convert the built object into a REST PATCH body.
    """

    def __init__(self, record_type):
        self._record_type = record_type

    def __call__(self, **kwargs):
        return {"_record_type": self._record_type, **kwargs}


class SOAPConnector(RESTConnector):
    """SOAPConnector shell — delegates all functionality to RESTConnector
    (REST API) and keeps SOAP-era call conventions working."""

    # ======================== SOAP shape compatibility ========================

    def get_data_type(self, data_type):
        """Return a SOAP-shape factory (e.g. for "ns21:PurchaseOrder").

        The factory produces a dict tagged with the derived REST record type
        ("PurchaseOrder" -> "purchaseOrder"), which update() recognizes.
        """
        name = data_type.split(":")[-1]
        record_type = name[:1].lower() + name[1:]
        return _SoapTypeFactory(record_type)

    # ======================== Write body sanitization ========================

    def _sanitize_transaction_body(self, record_type, record):
        """Strip SOAP/txmap legacy keys from a transaction write body.

        Returns a shallow copy without the keys; the input dict is NOT mutated
        (the side-effect logic in insert_update_transaction still reads notes /
        files / paymentMethod / customer fields from the original dict).
        Non-transaction records (customer etc.) use these keys as valid REST
        fields and pass through untouched.
        """
        if (
            record_type not in self.TRANSACTION_RECORD_TYPES
            or not isinstance(record, dict)
        ):
            return record

        body = dict(record)
        # Side-effect inputs and customer-resolution inputs never enter the body
        for key in ("notes", "files", "extCustomerId", "nsCustomerId"):
            body.pop(key, None)
        # paymentMethod is a valid REST body field on payment-style records only
        if record_type not in ("customerDeposit", "cashSale"):
            body.pop("paymentMethod", None)
        # Fields consumed only while resolving/creating the customer entity
        for key in ("firstName", "lastName", "companyName", "entityStatus"):
            body.pop(key, None)
        # createdFrom: a resolved ref {"id", "type"} is a valid REST field; an
        # unresolved internal-id string is a lookup leftover
        created_from = body.get("createdFrom")
        if created_from is not None and not isinstance(created_from, dict):
            body.pop("createdFrom", None)
        body.pop("createdFromInternalId", None)
        return body

    # ======================== Write entry points ========================

    def add(self, record_type, record, external_id=None):
        return super().add(
            record_type,
            self._sanitize_transaction_body(record_type, record),
            external_id=external_id,
        )

    def update(self, *args, **kwargs):
        """update(record_type, record_id, record) — REST style;
        update(soap_object) — SOAP style, converted to a REST PATCH body."""
        if len(args) == 1 and isinstance(args[0], dict) and "_record_type" in args[0]:
            obj = args[0]
            record_type = obj["_record_type"]
            record_id = obj.get("internalId", obj.get("id"))
            body = {}
            custom_field_list = obj.get("customFieldList")
            if isinstance(custom_field_list, dict):
                fields = custom_field_list.get("customField")
                if isinstance(fields, dict):
                    # get_custom_fields returns a flat {scriptId: value} dict
                    body.update(fields)
                elif isinstance(fields, list):
                    for field in fields:
                        body[field["scriptId"]] = field["value"]
            for key, value in obj.items():
                if key in ("_record_type", "internalId", "customFieldList"):
                    continue
                body[key] = value
            return super().update(record_type, record_id, body, **kwargs)
        if len(args) == 3:
            args = (args[0], args[1], self._sanitize_transaction_body(args[0], args[2]))
        return super().update(*args, **kwargs)

    def upsert(self, record_type, record_id, record, use_external_id=False):
        return super().upsert(
            record_type,
            record_id,
            self._sanitize_transaction_body(record_type, record),
            use_external_id=use_external_id,
        )

    # ======================== Record read wrapping ========================

    def search(self, record_type, condition=None, **kwargs):
        """Wrap search result rows so SOAP-shape attribute access works."""
        result = super().search(record_type, condition=condition, **kwargs)
        if isinstance(result, dict) and isinstance(result.get("records"), list):
            result["records"] = [_wrap(record) for record in result["records"]]
        return result

    def get(self, record_type, record_id, use_external_id=False):
        """Wrap a single fetched record so SOAP-shape attribute access works."""
        record = super().get(record_type, record_id, use_external_id=use_external_id)
        if isinstance(record, dict):
            return _wrap(record)
        return record
