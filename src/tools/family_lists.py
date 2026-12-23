"""Lets an assistant read shared lists and add items. It signs in with the account of the assistant.

The database checks every request. So an assistant sees only the lists that are shared with it,
and it cannot delete anything or change a text.

This file needs only Python. The original is agent/lists_client.py in the project "family-lists".
"""

import json
import secrets
import string
import time
import urllib.error
import urllib.request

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

    def open_items(self, list_name: str) -> list[str]:
        """The unchecked items, in the same order as on the screen."""
        found = self._find(list_name)
        items = [item for item in self._items(found["id"]) if not item["checked"]]

        def place(item):
            group = found["groups"].get(item["groupId"])
            block = (group["order"], item["groupId"]) if group else (item["order"], item["id"])
            return (*block, item["order"], item["id"])

        return [item["text"] for item in sorted(items, key=place)]

    def add(self, list_name: str, text: str) -> str:
        """Returns "added", "already open" or "unchecked". An item is never on the list twice."""
        text = " ".join(text.split())[:TEXT_MAX]
        if not text:
            raise ListsError("The item has no text.")
        found = self._find(list_name)
        items = self._items(found["id"])

        same = [item for item in items if item["text"].casefold() == text.casefold()]
        if any(not item["checked"] for item in same):
            return "already open"
        if same:
            self._save(found["id"], same[0]["id"], {"checked": False, "checkedAt": None}, new=False)
            return "unchecked"

        free = [
            item for item in items if item["groupId"] not in found["groups"] and not item["checked"]
        ]
        last = max((row["order"] for row in [*free, *found["groups"].values()]), default=0)
        letters = string.ascii_letters + string.digits
        self._save(
            found["id"],
            "".join(secrets.choice(letters) for _ in range(20)),
            {
                "text": text,
                "groupId": None,
                "order": max(int(time.time() * 1000), int(last) + 1),
                "checked": False,
                "checkedAt": None,
            },
            new=True,
        )
        return "added"

    # --- How it talks to the database ---

    def _lists(self) -> list[dict]:
        mine = {
            "fieldFilter": {
                "field": {"fieldPath": "members"},
                "op": "ARRAY_CONTAINS",
                "value": {"stringValue": self._email},
            }
        }
        return sorted(
            self._query({"from": [{"collectionId": "lists"}], "where": mine}),
            key=lambda row: row["order"],
        )

    def _find(self, name: str) -> dict:
        for found in self._lists():
            if found["title"].casefold() == name.strip().casefold():
                return found
        raise ListsError(f'No list with the name "{name}" is shared with this assistant.')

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
        return {"integerValue": str(value)} if isinstance(value, int) else {"stringValue": value}

    return {name: typed(value) for name, value in fields.items()}
