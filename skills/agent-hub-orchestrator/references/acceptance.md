# Real-world acceptance and human-in-the-loop (`agent-hub-orchestrator` steps 7–8)

## 7. Real-World Acceptance
After all tasks are merged, run the acceptance checklist in `plan-code-review-workflow` §5 (`references/acceptance-checklist.md` there).
- Dispatch to the first-pass tester from the role table. If it cannot drive a browser, use `muse` with `delegate` (login, 2FA, or CAPTCHA pauses at `waiting_for_user`; resume in step 8). The controller only spot-checks.
- Output format: `plan-code-review-workflow` §5. Fetch screenshots with `get_artifact`.
- Fixes that qualify use the small-change fast path (`plan-code-review-workflow` §7); re-test only the affected items. The controller spot-checks before declaring delivery.

## 8. Handle Human-in-the-Loop Browser Interventions (`waiting_for_user`)
When a browser executor such as `muse` hits a login wall, 2FA prompt, or CAPTCHA, `wait_for_task` returns `state: "waiting_for_user"` with `needs_user: true` and an `intervention` containing `intervention_id`.
- Stop polling and show the prompt or screenshot (via `get_artifact`) to the user.
- Wait for the user to confirm they finished the action in the browser.
- Call `resume_task` with a unique `request_id`, the `task_id`, and `intervention.intervention_id`, then continue with `wait_for_task`. Never resubmit or call `continue_task` for it.
