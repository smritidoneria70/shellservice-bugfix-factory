# ShellServices Bug-fix Factory

Local multi-agent bug-fix workflow for Azure DevOps `OC/ShellServices`.

The factory picks up Bugs that satisfy all four conditions:

- project `OC`
- work item type `Bug`
- tag `ShellServicesFactory`
- assigned to the signed-in user (`@Me`)

Each bug runs in an isolated local worktree through:

```text
Planner -> Coder -> Reviewer -> Tester -> Draft PR
```

The Planner and Reviewer are read-only Copilot CLI stages. The Coder edits
only its disposable worktree. The Tester always builds:

```text
sources/ShellServiceCore.sln
```

The final stage creates a **draft** PR only. It never publishes, approves,
merges, or deploys a PR.

## Per-user setup

Each teammate runs their own copy. No shared server, database, checkout, or
Copilot account is required.

### Prerequisites

- Python 3.10+
- Git
- .NET SDK required by `ShellServiceCore.sln`
- GitHub Copilot CLI (`copilot`) installed and authenticated
- Azure CLI installed and authenticated with access to `Office/OC/ShellServices`

```powershell
az login
copilot login
```

### Install

```powershell
git clone <bugfix-factory-repository-url>
cd shellservice-bugfix-factory
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .[dev,web]
```

Clone ShellServices separately:

```powershell
git clone https://office.visualstudio.com/DefaultCollection/OC/_git/ShellServices C:\src\ShellServices
```

Edit `config/config.yaml` and set the local path:

```yaml
coding:
  shellservices_checkout_path: "C:\\src\\ShellServices"
```

Alternatively, keep the shared config blank and set a per-machine environment
variable:

```powershell
$env:BFF_SHELLSERVICES_CHECKOUT_PATH = "C:\\src\\ShellServices"
```

Do not commit a personal path. The file is intentionally blank in the
shared repository.

### Start the UI

```powershell
bff ui
```

Open `http://127.0.0.1:8899`.

The UI is local to each teammate. Start automation only after confirming the
checkout path, Azure DevOps identity, and Copilot model are correct.

## Automation and authorization

Automation is configured to create draft PRs automatically after all gates
pass. The gates are:

1. Planner produces an evidence-backed plan.
2. Coder changes only its isolated worktree.
3. Reviewer approves the actual diff.
4. Tester successfully builds `sources/ShellServiceCore.sln`.
5. Draft PR creation succeeds.

Automation does not publish or merge PRs. Each teammate's Azure DevOps
identity is used, and `AssignedTo = @Me` means their copy only picks up bugs
assigned to them.

## Commands

```powershell
bff poll                         # one pickup poll
bff run --ado-id 12345678        # run one bug, including draft PR stage
bff ui                           # start dashboard/API
pytest                           # run local tests
```

## Local state

The SQLite database is stored under `data/bugfix_factory.db` and is
gitignored. Copilot usage files/logs and disposable worktrees are also local
and gitignored. Never commit credentials, PATs, Copilot logs, or local
worktree contents.
