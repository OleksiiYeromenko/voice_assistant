"""Lets an assistant read shared lists and add items. It signs in with the account of the assistant.

The database checks every request. So an assistant sees only the lists that are shared with it,
and it cannot delete anything or change a text.

This file needs only Python. The original is agent/lists_client.py in the project "family-lists".
"""

from __future__ import annotations

import json
import secrets
import string
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

TIMEOUT_S = 8
TEXT_MAX = 500


class ListsError(Exception):
    """Says in plain words why the lists did not work."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class FamilyLists:
    def __init__(self, project: str, api_key: str, email: str, password: str):
        self._base = "https://firestore.googleapis.com"
        self._root = f"projects/{project}/databases/(default)/documents"
        self._api_key, self._email, self._password = api_key, email, password
        self._token, self._valid_until = "", 0.0

    # --- What an assistant can do ---

    def list_names(self) -> list[str]:
        return [found["title"] for found in self._lists()]

    def open_groups(self, list_name: str) -> list[tuple[str, list[str]]]:
        """The unchecked items as (group, items), in the same order as on the screen.

        Items without a group have the group "". Empty groups are included.
        """
        found = self._find(list_name)
        items = [item for item in self._items(found["id"]) if not item["checked"]]
        items.sort(key=lambda item: (item["order"], item["id"]))

        blocks = [
            (group["order"], key, group["name"], [i["text"] for i in items if i["groupId"] == key])
            for key, group in found["groups"].items()
        ]
        free = [item for item in items if item["groupId"] not in found["groups"]]
        blocks += [(item["order"], item["id"], "", [item["text"]]) for item in free]

        rows: list[tuple[str, list[str]]] = []
        for _, key, name, texts in sorted(blocks):
            if rows and key not in found["groups"] and rows[-1][0] == "":
                rows[-1][1].extend(texts)
            else:
                rows.append((name, texts))
        return rows

    def open_items(self, list_name: str) -> list[str]:
        """The unchecked items, in the same order as on the screen."""
        return [text for _, texts in self.open_groups(list_name) for text in texts]

    def add(self, list_name: str, text: str, group: str = "") -> str:
        """Returns "added", "already open" or "unchecked". An item is never on the list twice."""
        text = " ".join(text.split())[:TEXT_MAX]
        if not text:
            raise ListsError("The item has no text.")
        found = self._find(list_name)
        group_id = self._find_group(found, group)
        items = self._items(found["id"])

        same = [item for item in items if item["text"].casefold() == text.casefold()]
        if any(not item["checked"] for item in same):
            return "already open"
        if same:
            change = {"checked": False, "checkedAt": None}
            self._save(found["id"], same[0]["id"], change, new=False)
            return "unchecked"

        # The new item comes last in its group, or last in the list.
        known = found["groups"]
        row = [
            i
            for i in items
            if not i["checked"] and (i["groupId"] if i["groupId"] in known else None) == group_id
        ]
        last = max((r["order"] for r in [*row, *([] if group_id else known.values())]), default=0)
        letters = string.ascii_letters + string.digits
        new_id = "".join(secrets.choice(letters) for _ in range(20))
        order = max(int(time.time() * 1000), int(last) + 1)
        item = {
            "text": text,
            "groupId": group_id,
            "order": order,
            "checked": False,
            "checkedAt": None,
        }
        self._save(found["id"], new_id, item, new=True)
        return "added"

    def check(self, list_name: str, text: str) -> bool:
        """Checks an open item. Returns False if there is no open item with this text."""
        found = self._find(list_name)
        wanted = " ".join(text.split()).casefold()
        same = [
            i
            for i in self._items(found["id"])
            if not i["checked"] and i["text"].casefold() == wanted
        ]
        for item in same:
            change = {"checked": True, "checkedAt": datetime.now(timezone.utc)}
            self._save(found["id"], item["id"], change, new=False)
        return bool(same)

    # --- How it talks to the database ---

    def _lists(self) -> list[dict]:
        mine = {
            "fieldFilter": {
                "field": {"fieldPath": "members"},
                "op": "ARRAY_CONTAINS",
                "value": {"stringValue": self._email},
            }
        }
        rows = self._query({"from": [{"collectionId": "lists"}], "where": mine})
        for row in rows:
            # If one person deletes a group while another one renames it, only a part of it is left.
            row["groups"] = {
                k: {"name": "", "order": 0, **group} for k, group in row["groups"].items()
            }
        return sorted(rows, key=lambda row: row["order"])

    def _find(self, name: str) -> dict:
        for found in self._lists():
            if found["title"].casefold() == name.strip().casefold():
                return found
        raise ListsError(f'No list with the name "{name}" is shared with this assistant.')

    @staticmethod
    def _find_group(found: dict, name: str) -> str | None:
        if not name.strip():
            return None
        for key, group in found["groups"].items():
            if group["name"].casefold() == name.strip().casefold():
                return key
        names = ", ".join(group["name"] for group in found["groups"].values() if group["name"])
        raise ListsError(f'{found["title"]} has no group "{name}". Its groups: {names or "none"}.')

    def _items(self, list_id: str) -> list[dict]:
        return self._query({"from": [{"collectionId": "items"}]}, f"/lists/{list_id}")

    def _query(self, query: dict, path: str = "") -> list[dict]:
        rows = self._call(f"{path}:runQuery", {"structuredQuery": query})
        documents = [row["document"] for row in rows if "document" in row]
        return [
            {"id": document["name"].rsplit("/", 1)[1], **_from_json(document["fields"])}
            for document in documents
        ]

    def _save(self, list_id: str, item_id: str, change: dict, new: bool) -> None:
        change = {**change, "updatedBy": self._email}
        write = {
            "update": {
                "name": f"{self._root}/lists/{list_id}/items/{item_id}",
                "fields": _to_json(change),
            },
            "updateTransforms": [{"fieldPath": "updatedAt", "setToServerValue": "REQUEST_TIME"}],
            "currentDocument": {"exists": not new},
        }
        if not new:
            write["updateMask"] = {"fieldPaths": list(change)}
        try:
            self._call(":commit", {"writes": [write]})
        except ListsError as error:
            # The first try was saved, but its answer got lost. The second try then finds the item.
            if not (new and error.code == 409):
                raise

    def _call(self, path: str, body: dict):
        self._sign_in()
        return self._send(
            f"{self._base}/v1/{self._root}{path}", body, {"Authorization": f"Bearer {self._token}"}
        )

    def _sign_in(self) -> None:
        if time.time() < self._valid_until:
            return
        answer = self._send(
            f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={self._api_key}",
            {"email": self._email, "password": self._password, "returnSecureToken": True},
            {},
        )
        self._token = answer["idToken"]
        self._valid_until = time.time() + int(answer["expiresIn"]) - 300

    @staticmethod
    def _send(url: str, body: dict, headers: dict):
        """Tries twice. This is safe, because no request here can do its work two times."""
        request = urllib.request.Request(
            url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers}
        )
        for is_last in (False, True):
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as answer:
                    return json.load(answer)
            except urllib.error.HTTPError as error:
                if is_last or error.code < 500:
                    raise ListsError(_reason(error), error.code) from None
            except OSError as error:
                if is_last:
                    raise ListsError("There is no connection to the lists.") from error


def _reason(error: urllib.error.HTTPError) -> str:
    try:
        body = json.load(error)
        message = (body[0] if isinstance(body, list) else body)["error"]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        message = "no details"
    return f"Firebase refused the request ({error.code}): {message.strip()}"


def _from_json(fields: dict) -> dict:
    def value(typed: dict):
        kind, content = next(iter(typed.items()))
        if kind == "mapValue":
            return _from_json(content.get("fields", {}))
        if kind == "arrayValue":
            return [value(row) for row in content.get("values", [])]
        return int(content) if kind == "integerValue" else content

    return {name: value(typed) for name, typed in fields.items()}


def _to_json(fields: dict) -> dict:
    def typed(value):
        if value is None:
            return {"nullValue": None}
        if isinstance(value, bool):
            return {"booleanValue": value}
        if isinstance(value, datetime):
            return {"timestampValue": value.isoformat().replace("+00:00", "Z")}
        return {"integerValue": str(value)} if isinstance(value, int) else {"stringValue": value}

    return {name: typed(value) for name, value in fields.items()}
