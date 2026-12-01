# Secrets that must be reconfigured manually (NAMES ONLY — no values)

After a restore, the owner must re-create each of these in the new
environment. Nothing below is stored in this repo or in the Drive package.

| # | Name / variable | Purpose | Where it goes (new env) |
|---|---|---|---|
| 1 | OpenCode Go API key | Model calls (`glm-5.3`, `deepseek-v4.1-flash`, free models) via the secure surrogate path | Secure credential store (surrogate); `secrets.env` is only a fallback and must never be committed |
| 2 | Codex credentials (`~/.codex/auth.json`) | Codex construction (`gpt-6.2-sol` / `gpt-6.2-astra`) | Codex login on the new coordinator machine only; never copy `auth.json` to SSK or another machine |
| 3 | GitHub token (`gh` CLI / GitHub App) | Repo push/pull, PRs | `gh auth login` on the new machine |
| 4 | InstaBox API key | SSK machine start/stop/commands | Secure credential store; machine id is in `config.json` (`ssk_machine_id`) — the key is not |
| 5 | Google account (Drive) | Drive backup / restore | Owner's Google account, normal Drive connect flow |
| 6 | Gemini API key (if used) | Gemini model calls | Secure credential store |
| 7 | `~/.config/local_runner/secrets.env` contents | Fallback credential file for the runner | Re-created by the owner on the new machine, chmod 600, never in Git |

Also re-check at restore time: `config.json` fields that point at the old
machine (`github_repo`, `ssk_machine_id`, `free_model_pool_file`,
`ci_workflow`) and any absolute paths in `start_daemon.sh`.
