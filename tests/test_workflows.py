from __future__ import annotations

import unittest
from pathlib import Path

import yaml


class WorkflowTests(unittest.TestCase):
    def test_news_workflow_uses_freshness_gated_cadence(self) -> None:
        workflow = Path(".github/workflows/news.yml").read_text(encoding="utf-8")
        self.assertIn("name: News\n", workflow)
        # Several ticks per hour so dropped scheduled runs are made up quickly.
        self.assertIn('cron: "7,27,47 5-20 * * *"', workflow)
        self.assertIn("default: auto", workflow)
        self.assertIn("- auto", workflow)
        self.assertIn("Check scheduled cadence", workflow)
        self.assertIn("hour < 7 || hour >= 22", workflow)
        # Wall-clock hour parity skipped real work whenever ticks were dropped
        # or jittered; freshness of the persisted state decides instead.
        self.assertNotIn("hour % 2 == 1", workflow)
        self.assertIn("releases/tags/${STATE_RELEASE}", workflow)
        self.assertIn("STATE_ASSET: wazzup-state.zip", workflow)
        self.assertIn('CADENCE_INTERVAL_MINUTES: "100"', workflow)
        self.assertIn("FAILURE_BACKOFF_MINUTES:", workflow)
        self.assertIn('select(.conclusion == "failure" or .conclusion == "timed_out")', workflow)
        self.assertFalse(Path(".github/workflows/news-watchdog.yml").exists())

    def test_news_cadence_due_hours_match_briefing_config(self) -> None:
        # The gate must not let fresh state hide a due morning/evening briefing,
        # so its due hours have to follow the configured briefing times.
        workflow = yaml.safe_load(Path(".github/workflows/news.yml").read_text(encoding="utf-8"))
        cadence = next(step for step in workflow["jobs"]["generate"]["steps"] if step["name"] == "Check scheduled cadence")
        briefings = yaml.safe_load(Path("config/interests.yml").read_text(encoding="utf-8"))["briefings"]
        self.assertEqual(int(briefings["morningLocalTime"].split(":")[0]), int(cadence["env"]["MORNING_LOCAL_HOUR"]))
        self.assertEqual(int(briefings["eveningLocalTime"].split(":")[0]), int(cadence["env"]["EVENING_LOCAL_HOUR"]))
        self.assertIn("briefing is due but missing from the persisted state", cadence["run"])
        self.assertIn('echo "missing_briefing_kind=${due_kind}" >>"${GITHUB_OUTPUT}"', cadence["run"])
        generation = next(step for step in workflow["jobs"]["generate"]["steps"] if step["name"] == "Generate and persist retained news state")
        self.assertEqual(
            "${{ steps.cadence.outputs.missing_briefing_kind || inputs.forceBriefing || 'auto' }}",
            generation["env"]["FORCE_BRIEFING"],
        )

    def test_news_workflow_gated_dispatch_runs_the_scheduled_gate(self) -> None:
        # The trigger Worker (#373) dispatches with gated=true; such runs must
        # take the same freshness gate as schedule, while plain manual
        # dispatches still run unconditionally.
        workflow = yaml.safe_load(Path(".github/workflows/news.yml").read_text(encoding="utf-8"))
        triggers = workflow[True]
        self.assertIn("schedule", triggers)
        gated = triggers["workflow_dispatch"]["inputs"]["gated"]
        self.assertEqual("boolean", gated["type"])
        self.assertIs(False, gated["default"])
        self.assertIs(False, gated["required"])
        cadence = next(step for step in workflow["jobs"]["generate"]["steps"] if step["name"] == "Check scheduled cadence")
        self.assertEqual("${{ inputs.gated }}", cadence["env"]["GATED"])
        self.assertIn('if [[ "${EVENT_NAME}" != "schedule" && "${GATED}" != "true" ]]; then', cadence["run"])

    def test_stale_alarm_closes_only_after_a_pages_deploy(self) -> None:
        # Dispatching Pages is not a deploy, so only pages.yml reports fresh.
        news = Path(".github/workflows/news.yml").read_text(encoding="utf-8")
        self.assertNotIn("news-stale.yml", news)
        pages = yaml.safe_load(Path(".github/workflows/pages.yml").read_text(encoding="utf-8"))
        clear = pages["jobs"]["clear-stale-alarm"]
        self.assertEqual("pages", clear["needs"])
        self.assertEqual({"actions": "write"}, clear["permissions"])
        self.assertIn("gh workflow run news-stale.yml", clear["steps"][0]["run"])
        self.assertIn("-f state=fresh", clear["steps"][0]["run"])

    def test_stale_alarm_relay_matches_the_worker_settings(self) -> None:
        relay = yaml.safe_load(Path(".github/workflows/news-stale.yml").read_text(encoding="utf-8"))
        self.assertEqual({}, relay["permissions"])
        job = relay["jobs"]["alarm"]
        self.assertEqual({"contents": "read", "issues": "write"}, job["permissions"])
        step_env = job["steps"][-1]["env"]
        wrangler = Path("worker/wrangler.jsonc").read_text(encoding="utf-8")
        self.assertIn(f'"SITE_URL": "{step_env["SITE_URL"]}"', wrangler)
        self.assertIn(f'"STALE_AFTER_HOURS": "{step_env["STALE_AFTER_HOURS"]}"', wrangler)
        self.assertIn('"crons": ["17,47 5-20 * * *"]', wrangler)

    def test_copilot_agents_do_not_override_runtime_model_policy(self) -> None:
        for agent in ("wazzup-curator", "wazzup-transparency-reporter", "wazzup-writer"):
            with self.subTest(agent=agent):
                definition = Path(f".github/agents/{agent}.agent.md").read_text(encoding="utf-8")
                frontmatter = yaml.safe_load(definition.split("---", 2)[1])
                self.assertNotIn("model", frontmatter)

    def test_news_workflow_uses_python_policy_and_summarizes_failures(self) -> None:
        workflow = Path(".github/workflows/news.yml").read_text(encoding="utf-8")
        self.assertNotIn("COPILOT_MODEL:", workflow)
        self.assertNotIn("COPILOT_WRITER_MODEL:", workflow)
        self.assertNotIn("claude-", workflow)
        steps = yaml.safe_load(workflow)["jobs"]["generate"]["steps"]
        summary = next(step for step in steps if step["name"] == "Write workflow summary")
        generation = next(step for step in steps if step["name"] == "Generate and persist retained news state")
        pages = next(step for step in steps if step["name"] == "Deploy refreshed state to Pages")
        self.assertEqual("${{ always() && steps.cadence.outputs.should_run == 'true' }}", summary["if"])
        self.assertEqual("${{ steps.generation.outcome }}", summary["env"]["GENERATION_OUTCOME"])
        self.assertEqual("${{ steps.pages.outcome }}", summary["env"]["PAGES_OUTCOME"])
        self.assertEqual("generation", generation["id"])
        self.assertEqual("pages", pages["id"])
        self.assertIn("task news:generate", generation["run"])
        self.assertIn("Copilot model selections and policy errors", summary["run"])
        self.assertIn("Falling back to AI_PROVIDER=fake for this run", workflow)

    def test_news_workflow_dispatches_pages_deploy_for_every_trigger(self) -> None:
        workflow = Path(".github/workflows/news.yml").read_text(encoding="utf-8")
        self.assertIn("actions: write", workflow)
        self.assertIn("Deploy refreshed state to Pages", workflow)
        self.assertIn("gh workflow run pages.yml", workflow)
        self.assertIn("- Pages deployment dispatch: ${PAGES_OUTCOME}", workflow)

    def test_pages_workflow_runs_after_main_updates(self) -> None:
        workflow = Path(".github/workflows/pages.yml").read_text(encoding="utf-8")
        self.assertIn("push:", workflow)
        self.assertIn("branches:", workflow)
        self.assertIn("- main", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("workflow_run:", workflow)
        self.assertIn("python3 -m pip install --break-system-packages -r requirements.txt", workflow)
        self.assertIn("PYTHONPATH=src python3 -m unittest discover -s tests", workflow)
        self.assertIn("build-command: PYTHONPATH=src python3 scripts/pages_build.py", workflow)
        self.assertNotIn('export GITHUB_TOKEN="${{ github.token }}"', workflow)
        self.assertNotIn("mise install", workflow)

    def test_data_validation_accepts_legacy_latest_without_transparency_report(self) -> None:
        validator = Path("src/wazzup/validate_data.py").read_text(encoding="utf-8")
        self.assertIn("def validate_optional_transparency_report", validator)
        self.assertIn("if not present_keys:", validator)


if __name__ == "__main__":
    unittest.main()
