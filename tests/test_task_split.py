import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_agent import task_split, tasks, worker
from ai_agent.plan_state import PlanState, parse_plan_document

PLAN = json.dumps(
    {
        "branch": "feature/drag-todos",
        "summary": "Drag todo items in the PM window",
        "files": [],
        "steps": [],
        "risks": [],
        "repositories": [
            {"name": "ai-pm-agent", "changes": "move op in task_cli"},
            {"name": "ai-dashboard", "changes": "drag the PM list"},
        ],
    }
)
KNOWN = ("ai-pm-agent", "ai-dashboard", "ai-coding-agent")


def _plan(text: str = PLAN) -> PlanState:
    return PlanState(
        id="p1", feature="drag todos", revision=1, plan_text=text, approved=False
    )


class SplitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data: dict = {}

    def split(self, plan: PlanState | None = None) -> list[dict]:
        plan = plan or _plan()
        return task_split.split_plan(
            self.data, plan, parse_plan_document(plan.plan_text), KNOWN
        )

    def test_split_keeps_parent_planner_separate_from_child_planning(self) -> None:
        plan = _plan()
        plan.planning_ai = {"tool": "codex", "model": "gpt-6.1-sol"}
        first, second = self.split(plan)
        self.assertEqual(first["split_ai"], plan.planning_ai)
        self.assertEqual(second["split_ai"], plan.planning_ai)
        self.assertNotIn("planning_ai", first)
        self.assertNotIn("run", first)

    def test_one_todo_task_per_repository_in_order_each_after_the_last(self) -> None:
        first, second = self.split()
        self.assertEqual(
            (first["repo"], second["repo"]), ("ai-pm-agent", "ai-dashboard")
        )
        self.assertEqual((first["stage"], second["stage"]), ("todo", "todo"))
        self.assertEqual(first["title"], "drag todos (ai-pm-agent, part 1/2)")
        self.assertEqual((first["after"], second["after"]), (None, first["id"]))
        self.assertEqual({first["group"], second["group"]}, {"p1"})
        self.assertIn("Plan only this repository's part: move op", first["text"])
        self.assertIn("2. ai-dashboard: drag the PM list", first["text"])
        self.assertIn("Whole change: Drag todo items", second["text"])

    def test_the_planned_task_is_replaced_and_its_todo_goes_with_the_last_part(
        self,
    ) -> None:
        source = tasks.add_task(self.data, "drag todos", "ai-pm-agent", "3:abc")
        tasks.set_stage(source, "planned")
        source["autopilot"] = True
        source["plan_id"] = "p1"
        first, second = self.split()
        self.assertNotIn(source, tasks.tasks_of(self.data))
        self.assertEqual((first["todo"], second["todo"]), (None, "3:abc"))
        self.assertTrue(first["autopilot"] and second["autopilot"])

    def test_split_part_cannot_be_split_again(self) -> None:
        first, second = self.split()
        second.update(stage="planned", plan_id="p2")
        plan = _plan()
        plan.id = "p2"
        self.data["pending_plan"] = plan
        before = list(tasks.tasks_of(self.data))
        with self.assertRaisesRegex(task_split.SplitError, "already a repository part"):
            task_split.split_plan(
                self.data, plan, parse_plan_document(PLAN), KNOWN, "ai-dashboard"
            )
        self.assertEqual(tasks.tasks_of(self.data), before)
        self.assertIs(self.data["pending_plan"], plan)
        self.assertEqual(second["after"], first["id"])

    def test_scope_survives_a_long_original_request(self) -> None:
        plan = _plan()
        plan.feature = "original request " * 1000
        first, second = self.split(plan)
        self.assertTrue(second["text"].startswith("Assigned repository: ai-dashboard."))
        self.assertIn("Return only this repository", second["text"])
        self.assertIn("drag the PM list", second["text"])
        self.assertLessEqual(len(second["text"]), task_split.TEXT_LIMIT)

    def test_unknown_or_single_repositories_are_refused(self) -> None:
        data = json.loads(PLAN)
        data["repositories"][1]["name"] = "ai-unknown"
        with self.assertRaisesRegex(
            task_split.SplitError, "Not registered: ai-unknown"
        ):
            self.split(_plan(json.dumps(data)))
        data["repositories"] = [{"name": "ai-pm-agent", "changes": "x"}]
        with self.assertRaisesRegex(task_split.SplitError, "only this repository"):
            task_split.split_plan(
                self.data,
                _plan(json.dumps(data)),
                parse_plan_document(json.dumps(data)),
                KNOWN,
                "ai-pm-agent",
            )
        data["repositories"] = []
        with self.assertRaisesRegex(task_split.SplitError, "only this repository"):
            self.split(_plan(json.dumps(data)))
        self.assertEqual(tasks.tasks_of(self.data), [])

    def test_a_plan_for_another_single_repository_moves_there(self) -> None:
        data = json.loads(PLAN)
        data["repositories"] = [{"name": "ai-dashboard", "changes": "logs scroll"}]
        self.data["pending_plan"] = _plan(json.dumps(data))
        projects = [
            SimpleNamespace(
                name=name, repo_path="/repos/" + name, github_repository="owner/" + name
            )
            for name in KNOWN
        ]
        active = SimpleNamespace(name="ai-coding-agent")
        with (
            patch.object(task_split, "list_projects", return_value=projects),
            patch.object(task_split, "active_project", return_value=active),
        ):
            reply = task_split.split_pending(self.data)
        (task,) = tasks.tasks_of(self.data)
        self.assertEqual((task["repo"], task["stage"]), ("ai-dashboard", "todo"))
        self.assertEqual(task["title"], "drag todos (ai-dashboard)")
        self.assertIsNone(task["after"])
        self.assertIn("In this repository: logs scroll", task["text"])
        self.assertIn("Moved to ai-dashboard", reply)
        self.assertNotIn("pending_plan", self.data)

    def test_a_part_waits_for_verified_evidence_regardless_of_display_stage(
        self,
    ) -> None:
        first, second = self.split()
        self.assertIsNone(tasks.waiting_for(first, self.data))
        self.assertIsNotNone(tasks.waiting_for(second, self.data))
        self.assertIn("evidence unknown", tasks.view(second, self.data)["waiting_for"])
        self.assertEqual(tasks.view(second, self.data)["part"], 2)
        self.assertTrue(tasks.view(first, self.data)["blocks"])
        self.assertFalse(tasks.view(second, self.data)["blocks"])
        tasks.set_stage(first, "pr")
        self.assertIsNotNone(tasks.waiting_for(second, self.data))
        self.assertFalse(tasks.view(first, self.data)["blocks"])
        tasks.tasks_of(self.data).remove(first)
        self.assertIsNotNone(tasks.waiting_for(second, self.data))

    def test_the_worker_skips_a_waiting_part(self) -> None:
        first, second = self.split()
        self.data["worker"] = {"enabled": True}
        tasks.set_stage(first, "blocked")
        decision = worker.decide(self.data, tasks.tasks_of(self.data), {}, 0.0)
        self.assertIn("evidence unknown", decision.status)
        tasks.set_stage(first, "pr")
        decision = worker.decide(self.data, tasks.tasks_of(self.data), {}, 0.0)
        self.assertIsNone(decision.task)

    def test_split_pending_drops_the_plan_and_says_what_comes_next(self) -> None:
        self.data.update(pending_plan=_plan(), pending_implementation={"x": 1})
        projects = [
            SimpleNamespace(
                name=name, repo_path="/repos/" + name, github_repository="owner/" + name
            )
            for name in KNOWN
        ]
        active = SimpleNamespace(name="ai-pm-agent")
        with (
            patch.object(task_split, "list_projects", return_value=projects),
            patch.object(task_split, "active_project", return_value=active),
        ):
            reply = task_split.split_pending(self.data)
        self.assertNotIn("pending_plan", self.data)
        self.assertNotIn("pending_implementation", self.data)
        self.assertIn("Split into 2 tasks", reply)
        self.assertIn("1. ai-pm-agent\n2. ai-dashboard", reply)
        with self.assertRaisesRegex(task_split.SplitError, "No pending plan"):
            task_split.split_pending(self.data)


class MilestoneSplitTests(unittest.TestCase):
    def setUp(self):
        self.data = {}
        raw = json.loads(PLAN)
        raw["repositories"] = [
            {"name": "ai-coding-agent", "changes": "context controls"}
        ]
        raw["scope_assessment"] = {
            "recommend_split": True,
            "reason": "Independent checks",
            "milestones": [
                {"title": "Manage revisions", "acceptance": "Reject stale revisions"},
                {"title": "Expose status", "acceptance": "Redact secrets"},
            ],
        }
        self.plan = _plan(json.dumps(raw))

    def split(self):
        return task_split.split_plan(
            self.data,
            self.plan,
            parse_plan_document(self.plan.plan_text),
            KNOWN,
            "ai-coding-agent",
        )

    def test_milestones_keep_repo_acceptance_todo_images_and_dependency_links(self):
        previous = tasks.add_task(self.data, "prerequisite", "ai-coding-agent", None)
        source = tasks.add_task(
            self.data, "context controls", "ai-coding-agent", "3:abc"
        )
        source.update(
            stage="planned",
            plan_id=self.plan.id,
            autopilot=True,
            group="earlier",
            group_title="Original request",
            part=2,
            parts=3,
            after=previous["id"],
        )
        successor = tasks.add_task(self.data, "dependent", "ai-dashboard", None)
        successor["after"] = source["id"]
        self.plan.images = [{"id": "image-1"}]
        first, last = self.split()
        self.assertEqual([first["repo"], last["repo"]], ["ai-coding-agent"] * 2)
        self.assertEqual(first["title"], "Manage revisions")
        self.assertEqual(first["group_title"], "context controls")
        self.assertEqual(last["group_title"], "context controls")
        self.assertEqual(
            first["group_path"],
            [{"group": "earlier", "title": "Original request", "part": 2, "parts": 3}],
        )
        self.assertEqual(last["group_path"], first["group_path"])
        self.assertIn("Acceptance: Reject stale revisions", first["text"])
        self.assertEqual(first["after"], previous["id"])
        self.assertEqual(last["after"], first["id"])
        self.assertEqual(successor["after"], last["id"])
        self.assertEqual([first["todo"], last["todo"]], [None, "3:abc"])
        self.assertTrue(first["autopilot"] and last["autopilot"])
        self.assertEqual(last["images"], self.plan.images)
        self.assertNotIn(source, tasks.tasks_of(self.data))
        self.assertIsNotNone(tasks.waiting_for(last, self.data))

    def test_split_pending_clears_plan_and_reports_milestones(self):
        self.data["pending_plan"] = self.plan
        with (
            patch.object(
                task_split,
                "active_project",
                return_value=SimpleNamespace(name="ai-coding-agent"),
            ),
            patch.object(
                task_split,
                "list_projects",
                return_value=[
                    SimpleNamespace(
                        name=n, repo_path="/repos/" + n, github_repository="owner/" + n
                    )
                    for n in KNOWN
                ],
            ),
        ):
            reply = task_split.split_pending(self.data)
        self.assertIn("one per milestone", reply)
        self.assertIn("Manage revisions", reply)
        self.assertNotIn("pending_plan", self.data)

    def test_one_milestone_cannot_be_split(self):
        raw = json.loads(self.plan.plan_text)
        raw["scope_assessment"]["milestones"] = raw["scope_assessment"]["milestones"][
            :1
        ]
        self.plan.plan_text = json.dumps(raw)
        with self.assertRaises(task_split.SplitError):
            self.split()
        self.assertEqual(tasks.tasks_of(self.data), [])

    def test_milestones_pin_new_dependency_edges_and_preserve_external_edges(self):
        source = tasks.add_task(self.data, "context controls", "ai-coding-agent", None)
        source.update(stage="planned", plan_id=self.plan.id)
        scope = {
            "owner_id": str(task_split.CHAT_ID),
            "repository": {
                "project_name": "ai-coding-agent",
                "repo_path": "/repos/ai-coding-agent",
                "github_repository": "owner/ai-coding-agent",
            },
        }
        incoming = {
            "task_id": "previous",
            "scope": scope,
            "policy": "deployed",
            "revision": 1,
        }
        source["dependencies"] = [incoming]
        successor = tasks.add_task(self.data, "consumer", "ai-dashboard", None)
        successor["dependencies"] = [
            {
                "task_id": source["id"],
                "scope": scope,
                "policy": "merged_in_checkout",
                "revision": 1,
                "attempt": {"old": True},
                "override": {"old": True},
            }
        ]
        first, last = task_split.split_plan(
            self.data,
            self.plan,
            parse_plan_document(self.plan.plan_text),
            KNOWN,
            "ai-coding-agent",
            {"ai-coding-agent": scope["repository"]},
        )
        self.assertEqual(first["dependencies"], [incoming])
        self.assertEqual(last["dependencies"][0]["task_id"], first["id"])
        self.assertEqual(last["dependencies"][0]["policy"], "merged_in_checkout")
        self.assertEqual(last["dependencies"][0]["scope"], first["dependency_scope"])
        edge = successor["dependencies"][0]
        self.assertEqual(edge["task_id"], last["id"])
        self.assertEqual(edge["scope"], last["dependency_scope"])
        self.assertNotIn("attempt", edge)
        self.assertNotIn("override", edge)
