"""Long package-manager preparation acknowledges the human decision before running."""
import asyncio
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kitt.daemon.server import DaemonServer


class TestPreparationApprovalAck(unittest.IsolatedAsyncioTestCase):
    async def test_approval_rpc_returns_while_preparation_is_still_running(self):
        with tempfile.TemporaryDirectory() as root:
            server = DaemonServer(workspace_root=root)
            grant = SimpleNamespace(turn_id="turn", conversation_id="session")
            rt = SimpleNamespace(
                approval=SimpleNamespace(issue_grant=Mock(return_value=grant)),
                goals=SimpleNamespace(block_waiting_contract=Mock()),
            )
            item = {
                "approval_id": "request", "conversation_id": "session", "turn_id": "turn",
                "workspace_id": "workspace", "action_hash": "hash", "tool_name": "project.prepare",
            }
            started, finish = threading.Event(), threading.Event()

            def slow_preparation(runtime, approved):
                self.assertIs(runtime, rt)
                self.assertIs(approved, grant)
                started.set()
                self.assertTrue(finish.wait(3))
                return SimpleNamespace(handled=True, success=True)

            try:
                with (
                    patch.object(server, "_prune_direct_pending"),
                    patch.object(server, "_approval_payloads", side_effect=[[item], []]),
                    patch("kitt.daemon.server.goal_id_for_pending_turn", return_value="goal"),
                    patch("kitt.daemon.server.resolve_goal_approval", side_effect=slow_preparation) as resolve,
                ):
                    response = await asyncio.wait_for(
                        server._approval_action(rt, "approval.approve", "request", "session"), 1,
                    )
                    self.assertEqual(response["decision"], "approved")
                    self.assertEqual(response["execution_status"], "running")
                    self.assertTrue(await asyncio.to_thread(started.wait, 1))
                    self.assertFalse(finish.is_set())
                    self.assertEqual(len(server._goal_preparations), 1)
                    with self.assertRaisesRegex(ValueError, "no longer pending"):
                        await server._approval_action(rt, "approval.approve", "request", "session")
                    rt.approval.issue_grant.assert_called_once()
                    finish.set()
                    await asyncio.wait_for(asyncio.gather(*tuple(server._goal_preparations)), 2)
                    resolve.assert_called_once_with(rt, grant)
                    rt.goals.block_waiting_contract.assert_not_called()
            finally:
                finish.set()
                if server._goal_preparations:
                    await asyncio.gather(*tuple(server._goal_preparations), return_exceptions=True)
                server._blocking_executor.shutdown(wait=True)

    async def test_pending_list_exposes_bound_preparation_not_replay_envelope(self):
        import json
        from contextlib import nullcontext
        from kitt.tools.policy_engine import PolicyEngine

        with tempfile.TemporaryDirectory() as root:
            server = DaemonServer(workspace_root=root)
            args = {"toolchain": "maven", "project": "pom.xml", "cache": ".cache",
                    "argv": ["mvn", "dependency:go-offline"], "offline_argv": ["mvn", "-o", "test"],
                    "network": True}
            digest = PolicyEngine.generate_action_hash("project.prepare", args)
            row = {
                "approval_id": "request", "conversation_id": "session", "turn_id": "turn",
                "workspace_id": "workspace", "action_hash": digest, "arguments_hash": digest,
                "tool_name": "project.prepare", "risk_level": "MEDIUM", "requested_at": 1,
                "expires_at": 0, "normalized_args_json": json.dumps({
                    "operation": "project.prepare", "arguments": args,
                }), "affected_paths_json": "[]", "security_context_json": "{}",
            }
            conn = SimpleNamespace(execute=lambda *_args: SimpleNamespace(fetchall=lambda: [row]))
            rt = SimpleNamespace(workspace_id="workspace", database=SimpleNamespace(
                get_connection=lambda: nullcontext(conn)))
            try:
                with patch.object(server, "_prune_direct_pending"):
                    [item] = server._approval_payloads(rt)
                    self.assertEqual(item["tool_name"], "project.prepare")
                    self.assertEqual(item["arguments"], args)
                    row["normalized_args_json"] = json.dumps({
                        "operation": "project.prepare", "arguments": {**args, "network": False},
                    })
                    [item] = server._approval_payloads(rt)
                    self.assertEqual(item["arguments"], {})
            finally:
                server._blocking_executor.shutdown(wait=True)
