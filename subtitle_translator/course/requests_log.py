"""Subscription requests. Only the main thread spends the budget and writes SQLite."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import contract
from .catalog import digest, encode
from .codex import BadReply, Paused

# The v2 draft fingerprint includes this historical salt. Preserve those exact
# hits when the source, draft instructions, schema, model and effort still match.
LEGACY_VERSION = "dd4d6a3e50134f1c93cf78ba2afbc4b24e55b37d96ad6f1538038b518af410fb"


def validate_json(obj, schema):
    # The CLI enforces the schema too. Do not trust partially written replies,
    # manual edits, or an older client silently ignoring the supplied schema.
    expected = {"array": list, "object": dict, "integer": int, "string": str}[schema["type"]]
    if type(obj) is not expected:
        raise BadReply("Wrong response type")
    if "enum" in schema and obj not in schema["enum"]:
        raise BadReply("Unknown response category")
    if expected is dict:
        if obj.keys() != schema["properties"].keys():
            raise BadReply("Wrong response fields")
        for key, subschema in schema["properties"].items():
            validate_json(obj[key], subschema)
    if expected is list:
        for item in obj:
            validate_json(item, schema["items"])


def ordered(obj, schema):
    """Replay exactly the same downstream prompt after SQLite sorts JSON keys."""
    if isinstance(obj, dict):
        return {k: ordered(obj[k], v) for k, v in schema["properties"].items()}
    if isinstance(obj, list):
        return [ordered(v, schema["items"]) for v in obj]
    return obj


class Requests:
    def __init__(self, db, provider, options, budget):
        self.db, self.provider, self.options, self.budget = db, provider, options, budget

    def _cached(self, key, fingerprint, schema, validate):
        cached = self.db.execute(
            """SELECT id, job, response, checksum FROM calls
            WHERE fingerprint=? AND status='ok' ORDER BY id DESC LIMIT 1""",
            (fingerprint,),
        ).fetchone()
        if cached:
            reply = json.loads(cached["response"])
            if digest([fingerprint, reply]) != cached["checksum"]:
                raise ValueError("Corrupt cached response")
            validate_json(reply, schema)
            validate(reply)
            if cached["job"] != key:
                # A new job can share a draft with an older reviewer configuration.
                # Keep its sample metrics once, without copying the response.
                with self.db:
                    self.db.execute(
                        """INSERT INTO calls(job,stage,model,fingerprint,status,seconds,usage)
                           SELECT ?,stage,model,fingerprint,'reused',seconds,usage FROM calls
                           WHERE id=? AND NOT EXISTS (
                               SELECT 1 FROM calls WHERE job=? AND fingerprint=? AND status='reused')""",
                        (key, cached["id"], key, fingerprint),
                    )
            return ordered(reply, schema)

    def _request(self, model, prompt, schema, effort, validate):
        started, start, reply = time.time(), time.monotonic(), None
        status, error = "ok", None
        try:
            reply = self.provider.request(model, prompt, schema, effort=effort)
            validate_json(reply, schema)
            validate(reply)
            reply = ordered(reply, schema)
        except (BadReply, Paused, KeyboardInterrupt, OSError) as exc:
            error = exc
            status = (
                "malformed"
                if isinstance(exc, BadReply)
                else ("paused" if isinstance(exc, Paused) else "interrupted")
            )
        usage = {**self.provider.last, "started_unix": started, "effort": effort}
        return status, round(time.monotonic() - start, 3), usage, reply, error

    def batch(self, key, stage, models, data, schema, validate):
        """Submit independent opinions together. Persist a good peer even if one fails."""
        prompt = contract.request_text(
            stage, data, self.options.get("domain", contract.DEFAULT_DOMAIN)
        )
        replies, pending = {}, {}
        for i, model in enumerate(models):
            role = {"translate": "effort", "repair": "repair_effort"}.get(stage, "review_effort")
            if i:
                role = "second_review_effort"
            effort = self.options.get(role, "low")
            salt = LEGACY_VERSION if stage == "translate" else stage
            fingerprint = digest(
                [model, prompt, schema, salt] + ([] if effort == "low" else [effort])
            )
            hit = self._cached(key, fingerprint, schema, validate)
            if hit is not None:
                replies[model] = hit
            else:
                pending[model] = (fingerprint, effort)

        for attempt in range(2):
            if not pending:
                break
            batch = list(pending)[: self.budget]
            if not batch:
                raise Paused("Request budget reached. Resume with run.")
            self.budget -= len(batch)

            def ask(model):
                return self._request(model, prompt, schema, pending[model][1], validate)

            def completed():
                if len(batch) == 1:
                    yield batch[0], ask(batch[0])
                else:
                    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                        futures = {pool.submit(ask, model): model for model in batch}
                        for future in as_completed(futures):
                            yield futures[future], future.result()

            errors = []
            for model, (status, seconds, usage, reply, error) in completed():
                fingerprint, _ = pending[model]
                with self.db:
                    self.db.execute(
                        """INSERT INTO calls
                        (job,stage,model,fingerprint,status,seconds,usage,response,checksum)
                        VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            key,
                            stage,
                            model,
                            fingerprint,
                            status,
                            seconds,
                            encode(usage),
                            encode(reply),
                            digest([fingerprint, reply]),
                        ),
                    )
                if error is None:
                    replies[model] = reply
                    del pending[model]
                elif attempt or not isinstance(error, BadReply):
                    errors.append(error)
            if errors:
                raise errors[0]
        if pending:
            raise Paused("Request budget reached. Resume with run.")
        return [replies[model] for model in models]

    def one(self, key, stage, model, data, schema, validate):
        return self.batch(key, stage, [model], data, schema, validate)[0]
