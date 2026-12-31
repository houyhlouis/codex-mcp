"""Exercise pre-mode forms on the old fake-service contract, never the live broker."""

from codex_local_mcp.operation_contracts import REVIEW_OPERATION
from codex_local_mcp.protocol_tasks import ProtocolTasks as CurrentTasks, read_execution, update_execution
from codex_local_mcp.results import result_envelope, tool_result
from codex_local_mcp.security import BridgeError


class ProtocolTasks(CurrentTasks):
    """Only archived requests could open and resume a form without a mode."""

    async def handle(self, action, params):
        if action not in ("review_begin", "review_answer") or "mode" in params:
            return await super().handle(action, params)
        request_id, form = params["request_id"], params.get("form", False)
        if action == "review_begin":
            reply = await self.review_begin(request_id, form=form)
            if reply.get("resultType") == "input_required":
                # Recreate the old private binding for a new, unanswered test form.
                row = read_execution(self.store, reply["requestState"])
                for binding in row["inputs"].values():
                    binding["review_mode"] = None
                update_execution(self.store, row["id"], {"inputs": row["inputs"]}, expected=row["revision"])
            return reply
        row = self.review_record(params["requestState"])
        answers = params["inputResponses"]
        if (row["tool_name"] != REVIEW_OPERATION or row["state"] != "input_required"
                or len(row["inputs"]) != 1 or not isinstance(answers, dict) or answers.keys() != row["inputs"].keys()):
            raise BridgeError("No active human review matches this state", code="stale_request")
        binding, = row["inputs"].values()
        if (binding.get("review_mode") is not None or binding.get("issued") is not True
                or binding.get("request_id") != request_id or binding.get("generation") != row["generation"]
                or binding.get("turn_id") != row["turn_id"]):
            raise BridgeError("Review state belongs to a different request", code="stale_request")
        results = await self.apply_inputs(row, answers, form=form)
        result = results[0] if results else {"status": "pending", "request_id": request_id,
            "next_step": "Review was declined, dismissed, or unavailable; no Codex decision was sent"}
        return {"resultType": "complete", **tool_result(result_envelope(result, pending_request_id=request_id,
            request_id_kind="pending_request"), structured=True)}
