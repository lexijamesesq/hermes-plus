import unittest
from typing import Any
from unittest.mock import patch
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from linear.client import Linear, ProtocolError, Prompt


class Conversation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[tuple[str | None, dict[str, Any]]] = []
        self.responses: list[web.Response] = []

        async def respond(request: web.Request) -> web.Response:
            self.requests.append(
                (request.headers.get("Authorization"), await request.json())
            )
            return self.responses.pop(0)

        app = web.Application()
        app.router.add_post("/graphql", respond)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        session = ClientSession()
        self.addAsyncCleanup(session.close)

        original = session.post

        def post(url: str, **kwargs: Any) -> Any:
            self.assertEqual(url, "https://api.linear.app/graphql")
            return original(server.make_url("/graphql"), **kwargs)

        self.enterContext(patch.object(session, "post", post))
        self.client = Linear(session)

    async def test_autonomous_start_plan_question_and_result(self) -> None:
        self.responses.extend(
            [
                web.json_response(
                    {
                        "data": {
                            "agentSessionCreateOnIssue": {
                                "success": True,
                                "agentSession": {"id": "session"},
                            }
                        }
                    }
                ),
                web.json_response({"data": {"agentSessionUpdate": {"success": True}}}),
                web.json_response({"data": {"agentActivityCreate": {"success": True}}}),
                web.json_response({"data": {"agentActivityCreate": {"success": True}}}),
            ]
        )
        sid = await self.client.start("token", "issue")
        self.assertEqual(sid, "session")
        await self.client.plan("token", sid, [("Observe", "inProgress")])
        await self.client.publish("token", sid, "elicitation", "Continue?")
        await self.client.publish("fresh", sid, "response", "Verified")
        self.assertEqual(
            [pair[0] for pair in self.requests], ["Bearer token"] * 3 + ["Bearer fresh"]
        )
        writes = [body["variables"]["input"] for _, body in self.requests]
        self.assertEqual(writes[0], {"issueId": "issue"})
        self.assertEqual(
            writes[1], {"plan": [{"content": "Observe", "status": "inProgress"}]}
        )
        self.assertEqual(
            writes[2],
            {
                "agentSessionId": sid,
                "content": {"type": "elicitation", "body": "Continue?"},
            },
        )
        self.assertEqual(writes[3]["content"], {"type": "response", "body": "Verified"})

    async def test_partial_data_must_not_count_as_success_or_leak_errors(self) -> None:
        self.responses.append(
            web.json_response(
                {
                    "errors": [{"message": "sensitive"}],
                    "data": {
                        "agentSessionCreateOnIssue": {
                            "success": True,
                            "agentSession": {"id": "dubious"},
                        }
                    },
                }
            )
        )
        with self.assertRaises(ProtocolError) as caught:
            await self.client.start("token", "issue")
        self.assertNotIn("sensitive", str(caught.exception))

    async def test_rejected_write_and_throttle_never_retry_mutations(self) -> None:
        self.responses.extend(
            [
                web.json_response(
                    {"data": {"agentActivityCreate": {"success": False}}}
                ),
                web.Response(status=429, headers={"Retry-After": "9"}),
            ]
        )
        with self.assertRaises(ProtocolError):
            await self.client.publish("token", "session", "response", "Done")
        with self.assertRaises(ProtocolError) as caught:
            await self.client.start("token", "issue")
        self.assertEqual(caught.exception.retry_after, "9")
        # The shared budget holds later calls for at least a minute.
        with self.assertRaises(ProtocolError) as held:
            await self.client.start("token", "issue")
        self.assertEqual(held.exception.retry_after, "60")
        self.assertEqual(len(self.requests), 2)

    async def test_long_retry_after_holds_the_shared_budget(self) -> None:
        self.responses.append(web.Response(status=429, headers={"Retry-After": "300"}))
        for _ in range(2):
            with self.assertRaises(ProtocolError) as caught:
                await self.client.start("token", "issue")
        self.assertEqual(caught.exception.retry_delay(), 300)
        self.assertEqual(len(self.requests), 1)

    async def test_limit_without_retry_after_uses_exhausted_budget_reset(self) -> None:
        self.responses.append(
            web.Response(
                status=429,
                headers={
                    "X-RateLimit-Requests-Remaining": "0",
                    "X-RateLimit-Requests-Reset": "1120500",
                    "X-RateLimit-Complexity-Remaining": "400",
                    "X-RateLimit-Complexity-Reset": "2000000",
                },
            )
        )
        with (
            patch("time.time", return_value=1000),
            self.assertRaises(ProtocolError) as caught,
        ):
            await self.poll()
        self.assertEqual(caught.exception.retry_delay(), 121)
        with self.assertRaises(ProtocolError):
            await self.client.start("token", "issue")
        self.assertEqual(len(self.requests), 1)

    async def test_only_explicit_activity_types_cross_the_boundary(self) -> None:
        with self.assertRaises(ValueError):
            await self.client.publish("token", "session", "tool_call", "private")
        self.assertFalse(self.requests)

    def page(
        self,
        nodes: list[dict[str, Any]],
        cursor: str | None = None,
        *,
        viewer: str = "app",
        **changes: object,
    ) -> None:
        record: dict[str, object] = {
            "id": "session",
            "issue": {"id": "issue", "archivedAt": None},
            "appUser": {"id": "app", "organization": {"id": "workspace"}},
            "dismissedAt": None,
            "archivedAt": None,
            "activities": {
                "nodes": nodes,
                "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
            },
        }
        record.update(changes)
        self.responses.append(
            web.json_response(
                {
                    "data": {
                        "agentSession": record,
                        "viewer": {
                            "id": viewer,
                            "active": True,
                            "app": True,
                            "organization": {"id": "workspace"},
                        },
                    }
                }
            )
        )

    def prompt(
        self, key: str, user: str = "operator", stop: bool = False, second: int = 10
    ) -> dict[str, Any]:
        return {
            "id": key,
            "createdAt": f"2026-01-01T00:00:{second:02d}Z",
            "signal": "stop" if stop else None,
            "user": {"id": user, "active": True, "app": False},
            "content": {"__typename": "AgentActivityPromptContent", "body": "proceed"},
        }

    async def poll(
        self, *, reconciled: str | None = None, page_limit: int = 20
    ) -> list[Prompt]:
        return await self.client.prompts(
            "token",
            workspace="workspace",
            app="app",
            session="session",
            issue="issue",
            actor="operator",
            reconciled=reconciled,
            page_limit=page_limit,
        )

    async def test_read_checks_the_current_token_holder_in_one_request(self) -> None:
        self.page([self.prompt("reply")], viewer="different")
        with self.assertRaises(ProtocolError):
            await self.poll()
        self.assertEqual(len(self.requests), 1)
        self.assertIn("viewer", self.requests[0][1]["query"])

    async def test_stop_preempts_stale_work_across_pages(self) -> None:
        self.page(
            [
                self.prompt("next"),
                self.prompt("ignore", "stranger"),
            ],
            "cursor",
        )
        self.page([self.prompt("stop", stop=True), self.prompt("stale")])
        prompts = await self.poll()
        self.assertEqual(
            [(p.id, p.stop) for p in prompts], [("stop", True), ("next", False)]
        )
        self.assertEqual(self.requests[1][1]["variables"]["after"], "cursor")

    async def test_scope_changes_never_admit_a_prompt(self) -> None:
        for change in (
            {"id": "unexpected"},
            {"appUser": {"id": "another", "organization": {"id": "workspace"}}},
            {"appUser": {"id": "app", "organization": {"id": "another"}}},
            {"issue": {"id": "another"}},
            {"dismissedAt": "yesterday"},
            {"archivedAt": "today"},
        ):
            with self.subTest(change=change):
                self.page([self.prompt("next")], **change)
                with self.assertRaises(ProtocolError):
                    await self.poll()

    async def test_page_loop_cannot_return_a_partial_history(self) -> None:
        self.page([self.prompt("last")], "same")
        self.page([self.prompt("last")], "same")
        with self.assertRaises(ProtocolError):
            await self.poll()
        self.assertEqual(len(self.requests), 2)

    async def test_stop_does_not_wait_for_older_pages(self) -> None:
        self.page([self.prompt("stop", stop=True)], "older")
        self.page([self.prompt("stop", stop=True), self.prompt("stale")])
        prompts = await self.poll()
        self.assertEqual([p.id for p in prompts], ["stop"])
        self.assertEqual(len(self.requests), 1)

    async def test_duplicate_across_pages_returns_once(self) -> None:
        self.page([self.prompt("newest")], "older")
        self.page([self.prompt("newest"), self.prompt("previous")])
        self.assertEqual([p.id for p in await self.poll()], ["previous", "newest"])

    async def test_redirect_cannot_replay_a_write(self) -> None:
        self.responses.append(
            web.Response(status=307, headers={"Location": "/graphql"})
        )
        self.responses.append(
            web.json_response({"data": {"agentActivityCreate": {"success": True}}})
        )
        with self.assertRaises(ProtocolError):
            await self.client.publish("token", "session", "response", "Done")
        self.assertEqual(len(self.requests), 1)

    async def test_reject_ambiguous_or_missing_page_metadata(self) -> None:
        self.page(
            [],
            activities={
                "nodes": [self.prompt("action")],
                "pageInfo": {"hasNextPage": None, "endCursor": "older"},
            },
        )
        self.page([])
        with self.assertRaises(ProtocolError):
            await self.poll()
        self.assertEqual(len(self.requests), 1)

    async def test_malformed_activity_body_never_leaves_the_process(self) -> None:
        self.responses.append(
            web.json_response({"data": {"agentActivityCreate": {"success": True}}})
        )
        import json

        malformed = json.loads('{"raw":"private"}')
        with self.assertRaises(ValueError):
            await self.client.publish("token", "session", "response", malformed)
        self.assertFalse(self.requests)

    async def test_inactive_and_nonhuman_senders_cannot_supply_instructions(
        self,
    ) -> None:
        inactive = self.prompt("stale")
        inactive["user"]["active"] = False
        bot = self.prompt("peer")
        bot["user"]["app"] = True
        self.page([bot, inactive])
        self.assertEqual(await self.poll(), [])

    async def test_scope_change_while_paging_discards_all_prompts(self) -> None:
        self.page([self.prompt("new")], "cursor")
        self.page([self.prompt("old")], issue={"id": "another"})
        with self.assertRaises(ProtocolError):
            await self.poll()

    async def test_inverted_stop_page_fails_closed(self) -> None:
        self.page(
            [self.prompt("old", stop=True, second=1), self.prompt("new", second=2)]
        )
        with self.assertRaises(ProtocolError):
            await self.poll()

    async def test_inverted_order_across_pages_fails_closed(self) -> None:
        self.page([self.prompt("old", second=1)], "more")
        self.page([self.prompt("latest", second=2)])
        with self.assertRaises(ProtocolError):
            await self.poll()

    async def test_limit_never_returns_partial_instructions(self) -> None:
        for index in range(20):
            self.page([self.prompt(str(index))], f"cursor-{index}")
        with self.assertRaises(ProtocolError):
            await self.poll()
        self.assertEqual(len(self.requests), 20)

    async def test_reconciled_boundary_skips_older_pages(self) -> None:
        self.page([self.prompt("new"), self.prompt("known")], "more")
        self.page([self.prompt("stale")])
        prompts = await self.poll(reconciled="known")
        self.assertEqual([p.id for p in prompts], ["new"])
        self.assertEqual(len(self.requests), 1)

    async def test_explicit_recovery_scan_after_extended_downtime(self) -> None:
        for index in range(20):
            self.page([self.prompt(str(index))], f"cursor-{index}")
        self.page([self.prompt("oldest")])
        prompts = await self.poll(page_limit=21)
        self.assertEqual(
            [p.id for p in prompts], ["oldest", *[str(i) for i in reversed(range(20))]]
        )

    async def test_verify_distinguishes_rejection_from_incomplete_data(self) -> None:
        owner = {
            "id": "app",
            "app": True,
            "active": True,
            "organization": {"id": "workspace"},
        }
        issue = {"id": "issue", "archivedAt": None}

        async def verify(viewer: object, target: object) -> bool:
            self.responses.append(
                web.json_response({"data": {"viewer": viewer, "issue": target}})
            )
            return await self.client.verify("token", "workspace", "app", "issue")

        self.assertTrue(await verify(owner, issue))
        self.assertFalse(
            await verify(owner, dict(issue, archivedAt="2026-01-01T00:00:00Z"))
        )
        self.assertFalse(await verify(dict(owner, active=False), issue))
        self.assertFalse(await verify(dict(owner, app=False), issue))
        for viewer, target in (
            (None, issue),
            (owner, None),
            (owner, {}),
            ({}, issue),
            (dict(owner, app="true"), issue),
            (dict(owner, id=None), issue),
        ):
            with (
                self.subTest(viewer=viewer, target=target),
                self.assertRaises(ProtocolError),
            ):
                await verify(viewer, target)

    async def test_released_identity_and_team(self) -> None:
        viewer = dict(id="app", app=True, active=True, organization={"id": "workspace"})
        issue = dict(id="issue", archivedAt=None, team={"id": "team"})
        for team in ("team", "other"):
            self.responses.append(
                web.json_response({"data": dict(viewer=viewer, issue=issue)})
            )
            self.assertEqual(
                await self.client.verify(
                    "token", "workspace", "app", "issue", team=team
                ),
                team == "team",
            )

        user = dict(id="person", active=True, app=False)
        session = dict(
            id="session", appUser=viewer, archivedAt=None, dismissedAt=None, issue=issue
        )
        content = {"__typename": "AgentActivityPromptContent", "body": "check"}
        item = dict(
            id="activity",
            agentSession=session,
            user=user,
            promptAuthor=user,
            archivedAt=None,
            content=content,
            signal=None,
        )

        async def read(*nodes: dict[str, Any]) -> Prompt | None:
            self.responses.append(
                web.json_response(
                    {"data": dict(viewer=viewer, agentActivities=dict(nodes=nodes))}
                )
            )
            return await self.client.released(
                "token",
                workspace="workspace",
                team="team",
                app="app",
                issue="issue",
                session="session",
                activity="activity",
                operator="person",
            )

        self.assertEqual(await read(item), Prompt("activity", False, "check"))
        self.assertIsNone(await read())
        self.assertIsNone(await read(item, item))
        archived = "2026-01-01T00:00:00Z"
        variants: dict[str, dict[str, Any]] = {
            "activity": dict(id="other"),
            "author": dict(promptAuthor={"id": "other"}),
            "sender": dict(user=dict(user, id="other")),
            "inactive": dict(user=dict(user, active=False)),
            "bot": dict(user=dict(user, app=True)),
            "archived": dict(archivedAt=archived),
            "content": dict(
                content=dict(content, __typename="AgentActivityResponseContent")
            ),
            "session": dict(agentSession=dict(session, id="other")),
            "dismissed": dict(agentSession=dict(session, dismissedAt=archived)),
            "archived session": dict(agentSession=dict(session, archivedAt=archived)),
            "app": dict(agentSession=dict(session, appUser={"id": "other"})),
            "issue": dict(agentSession=dict(session, issue=dict(issue, id="other"))),
            "team": dict(
                agentSession=dict(session, issue=dict(issue, team={"id": "other"}))
            ),
            "closed": dict(
                agentSession=dict(session, issue=dict(issue, archivedAt=archived))
            ),
        }
        for name, changes in variants.items():
            with self.subTest(name):
                self.assertIsNone(await read(dict(item, **changes)))
