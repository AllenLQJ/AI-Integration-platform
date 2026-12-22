# Real-world acceptance and human-in-the-loop

## Acceptance
- What to test: the 实测验收 section of `references/checklists.md` in `plan-code-review-workflow`.
- If the tester cannot drive a browser, use `muse` with `delegate`. Fetch screenshots with `get_artifact`.
- After a fix, re-test only the affected items.

## Browser interventions (`waiting_for_user`)
When a browser executor such as `muse` hits a login wall, 2FA prompt or CAPTCHA, `wait_for_task` returns `state: "waiting_for_user"` with `needs_user: true` and an `intervention` containing `intervention_id`.
- Stop polling and show the prompt or screenshot (via `get_artifact`) to the user.
- Wait for the user to confirm they finished the action in the browser.
- Call `resume_task` with a unique `request_id`, the `task_id` and `intervention.intervention_id`, then continue waiting. Never resubmit or call `continue_task` for it.
