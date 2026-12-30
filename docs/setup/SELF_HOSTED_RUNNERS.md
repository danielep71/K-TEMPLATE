# 🖥️ Self-hosted runner deployment

This guide builds, runs and maintains self-hosted runners for the classes B
and C of the [runner architecture](../repo_governance/RUNNERS.md) on one
Windows 11 computer: the options and how they compare, the configuration it
recommends, the steps to set it up, and how to maintain and recover it. The
architecture holds the rules; this guide is how to meet them on the computer.
None of it is needed while the profile is `GITHUB_HOSTED`, the default.

Steps marked 🔑 need administrator rights on the computer. Check each one
against the computer's policies before you start. Where one is not allowed, do
not work around it: stay on `GITHUB_HOSTED`, which needs no computer at all.
The GitHub and Microsoft facts below were checked in their official
documentation on 2026-12-30; check them again before relying on one that
changed.

## 🧭 Before you start

- **Who registers a runner.** To add a runner to a repository of a personal
  account, you must be its owner ([adding
  runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)):
  I register every runner.
- **One registration per repository.** A runner of a personal account's
  repository serves that repository only ([runner
  scope](https://docs.github.com/en/actions/concepts/runners/self-hosted-runners)).
  Each repository that sends work to the computer has a runner registration of
  its own, in a folder of its own, and every Excel runner on the computer uses
  the same lock ([Excel on a self-hosted
  runner](../repo_governance/RUNNERS.md#excel-on-a-self-hosted-runner)).
- **Private repositories only.** A public repository runs no pull request on a
  self-hosted runner ([trust rule](../repo_governance/RUNNERS.md#trust-rule)).
- **What a runner saves.** Standard GitHub-hosted runners are free in public
  repositories, and self-hosted minutes are free everywhere ([Actions
  billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions)).
  A class B runner therefore saves billed minutes only for a private
  repository. A class C runner is the only place Excel work can run unattended
  at all.
- **What the runner reaches.** The computer must be able to make outbound
  HTTPS connections over port 443 ([self-hosted runners
  reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)).

## ⚖️ Options compared

Five ways to provide the runners, for classes B and C:

- **A. Native Windows runner:** the runner application on Windows itself,
  under a local account of its own.
- **B. Linux virtual machine on Hyper-V:** a Linux guest on the same computer,
  with the runner inside it.
- **C. WSL2:** the runner in a Linux distribution of the Windows Subsystem for
  Linux.
- **D. Separate physical computer:** a second computer that does nothing else.
- **E. Ephemeral runners:** a runner that takes one job and is then removed,
  rebuilt from a clean image for the next.

| Criterion | A. Native Windows | B. Hyper-V VM | C. WSL2 | D. Separate computer | E. Ephemeral |
| --- | --- | --- | --- | --- | --- |
| Class it can serve | C; B only for jobs written for Windows | B | B | B or C | B; C only with Office in the image |
| Setup complexity | Low | Medium | Low to medium | Low, once the hardware exists | High: image, rebuild and registration automation |
| CPU, RAM, disk | Shared with the computer; Excel's own needs while a job runs | A fixed share reserved for the guest, and its virtual disk | Shared, up to a configured limit | Its own | As B or D, per job |
| Security and isolation | Weakest: same operating system as my own account, separated by the account's rights | Strong: its own kernel, and no access to the host's files unless shared | Weak: tied to a Windows user, with Windows drives and programs reachable by default | Strongest: separate hardware | Strong, and no state between jobs |
| Reliability | Needs the computer on and the runner's account signed in | Starts with the computer, with no sign-in | Stops when idle unless configured otherwise | Independent of my computer | Depends on the rebuild automation |
| Compatibility with the workflows | Windows jobs; Excel | Linux jobs; tools the hosted image preinstalls must be installed | Linux jobs; as B | Either, as installed | As B or D |
| Automatic start and stop | A task at the account's sign-in; signing in automatically needs 🔑 autologon | Automatic start with the host, and a runner service in the guest | Tied to a Windows sign-in | Its own start-up | Rebuilt per job by automation |
| Unattended operation | Yes, while the account stays signed in; Microsoft does not support Office automation from a service | Yes | Limited | Yes | Yes |
| Windows updates and restarts | A restart ends the session: the runner is down until the account signs in again | The guest restarts with the host | As A | Its own update schedule | The rebuild resumes after the restart |
| Sleep or power off | Nothing runs; queued jobs wait, and fail after 24 hours | As A | As A | Nothing runs while it is off | As the host |
| Maintenance | Windows, Office, Python and Git; the runner updates itself | Linux updates and a clean checkpoint, as well as the runner | As B, plus WSL | A whole second computer | The image and the automation |
| Operating cost | No cloud cost; the computer stays on | No cloud cost; reserved memory | No cloud cost | A one-off hardware purchase, its electricity and, for class C, an Office licence | No cloud cost; the most upkeep |
| Main limits | Office automation outside its supported use; a hang or dialog affects the computer I use | Needs a Windows edition with Hyper-V and 🔑 to enable it | Weak isolation; idle shutdown; not built as a server | Another machine to buy, place and maintain | Each registration needs a token that a person or a privileged credential must provide |

Details behind the table:

- **A.** On Windows, the configuration script offers to install the runner as
  a service; otherwise `run.cmd` runs it in the signed-in session ([adding
  runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)).
  Microsoft does not recommend or support Office automation from an
  unattended, non-interactive component, services included ([server-side
  automation of
  Office](https://support.microsoft.com/en-us/visio/considerations-for-server-side-automation-of-office)).
  The runner therefore runs in the signed-in session of its own account, never
  as a service, for Excel work.
- **B.** Hyper-V comes with Windows 11 Pro, Enterprise and Education, not Home
  ([Hyper-V
  overview](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/overview?pivots=windows)).
  It needs virtualization turned on in the firmware ([hardware
  requirements](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/host-hardware-requirements))
  and at least 4 GB of memory, and enabling it needs an administrator
  ([installing
  Hyper-V](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/get-started/Install-Hyper-V)).
  A virtual machine can start by itself when Hyper-V starts
  (`AutomaticStartAction`,
  [Set-VM](https://learn.microsoft.com/en-us/powershell/module/hyper-v/set-vm?view=windowsserver2025-ps)),
  and applying a checkpoint returns it to an earlier state
  ([checkpoints](https://learn.microsoft.com/en-us/windows-server/virtualization/hyper-v/checkpoints)).
- **C.** WSL2 runs Linux in a lightweight utility virtual machine ([about
  WSL](https://learn.microsoft.com/en-us/windows/wsl/about)), and installing
  it needs an administrator ([installing
  WSL](https://learn.microsoft.com/en-us/windows/wsl/install)). By default its
  virtual machine may use half of the computer's memory and shuts down after
  60 seconds idle ([WSL
  configuration](https://learn.microsoft.com/en-us/windows/wsl/wsl-config)).
  By default a WSL distribution mounts the Windows drives and can start
  Windows programs (same page), so a job can reach what its Windows user can.
- **D.** It removes the shared-computer risks, at the cost of another
  computer.
- **E.** With `--ephemeral`, GitHub assigns a runner only one job
  ([self-hosted runners
  reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)).
  A just-in-time runner is created through the REST API, which needs the
  repository's administration permission ([runner
  API](https://docs.github.com/en/rest/actions/self-hosted-runners)). A
  registration token expires after one hour ([adding
  runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)).
  Rebuilding a runner per job without a person therefore needs a credential
  that can register runners, kept on the computer. A job that escaped its
  runner could then take it. This workstream introduces no such credential.
- **Every option.** Windows Update restarts a computer outside its active
  hours, 8 AM to 5 PM by default
  ([restarts](https://learn.microsoft.com/en-us/windows/deployment/update/waas-restart)).
  Asleep or hibernating, a computer appears off and runs no job; on a Modern
  Standby device, sleep keeps it only partly running ([power
  states](https://learn.microsoft.com/en-us/windows/win32/power/system-power-states)).
  A job queued while no runner can take it waits, and GitHub fails it after 24
  hours in the queue ([self-hosted runners
  reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)).

## ✅ Recommendation

The simplest secure configuration:

- **Class C: option A.** A native Windows runner under a dedicated local
  account without administrator rights, started at that account's sign-in,
  never as a service. It keeps its installation between jobs, and every Excel
  job takes the machine lock. It is the only option that runs Excel without a
  second Windows licence and Office installation, and the [Excel
  rules](../repo_governance/RUNNERS.md#excel-on-a-self-hosted-runner) bound
  what a job can do there.
- **Class B: none while the repositories are public.** Their GitHub-hosted
  minutes are free, so a runner of my own saves nothing and adds a risk. For a
  private repository whose minutes justify it: option B, a Linux virtual
  machine on Hyper-V with a persistent runner and a clean checkpoint to return
  to.
- **Not recommended:** option C, for its weak isolation; option D, until one
  computer is not enough; option E, because it needs a privileged credential
  on the computer.

Residual risks of this configuration:

| Risk | Mitigation |
| --- | --- |
| A job on the class C runner runs with the rights of the runner's account on the computer I use. | Only trusted events reach the runner; the account has no administrator rights and cannot read my folders; the Excel rules bound what a job does. |
| Office automation outside Microsoft's supported use: a dialog or hang. | The watchdog ends only the job's Excel and records why; Excel's first-run dialogs are closed once by hand. |
| The runner is down after a restart until the account signs in. | Sign in by hand after updates, or accept 🔑 autologon and its stored password; queued work waits up to 24 hours. |
| The class B runner keeps files and processes between jobs. | Clean checkouts, temporary folders removed in `always()` steps, and a return to the clean checkpoint during maintenance. |
| A runner that stays offline is removed by GitHub. | Re-register it ([disaster recovery](#-disaster-recovery)). |

## 🪟 Set up the class C runner

1. 🔑 Create a local standard account for the runner, with a strong password.
   It is not an administrator and has no Microsoft account.
2. Sign in as that account once:
   - open Excel, close its first-run dialogs, and check that it is activated;
   - in Excel, add the folder the runner will work in as a trusted location,
     and tick **Subfolders of this location are also trusted**: each job
     builds its workbook several folders below it ([Excel on a self-hosted
     runner](../repo_governance/RUNNERS.md#excel-on-a-self-hosted-runner)). A
     file in a trusted location opens without the Trust Center's checks
     ([trusted
     locations](https://support.microsoft.com/en-us/office/security-privacy/add-remove-or-change-a-trusted-location-in-microsoft-office)).
     Only local folders are allowed by default, and a policy can turn trusted
     locations off ([trusted locations for
     administrators](https://learn.microsoft.com/en-us/microsoft-365-apps/security/trusted-locations)).
     Where a policy forbids it, stop here: Excel work cannot run unattended on
     this computer;
   - install Python 3.11 or later and Git for this account. A per-user
     installation needs no administrator rights where the installer offers
     one.
3. In the repository, open **Settings > Actions > Runners > New self-hosted
   runner**, choose Windows x64, and run the commands it shows in a folder of
   the runner's account, one folder per repository. Give `config.cmd` the
   label `excel`, and answer **No** when it offers to run the runner as a
   service. GitHub adds the labels `self-hosted`, the operating system and the
   architecture itself ([runner
   labels](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/use-in-a-workflow)).
4. Make sure the runner's account can create the machine lock's folder,
   `%ProgramData%\k-ci`. 🔑 Create it and grant the account write access if it
   cannot.
5. Start the runner at sign-in: a scheduled task of the runner's account,
   triggered at its sign-in, that runs `run.cmd` in each runner folder. A task
   for your own account needs no administrator rights.
6. Choose how the account signs in after a restart: by hand, or 🔑 with
   automatic sign-in. Sysinternals Autologon keeps the password as an LSA
   secret, which any administrator of the computer can read
   ([Autologon](https://learn.microsoft.com/en-us/sysinternals/downloads/autologon)).
7. Keep the computer awake while the runner should take work, and set Windows
   Update's active hours to cover those hours.
8. Run the checks of each rule in [Excel on a self-hosted
   runner](../repo_governance/RUNNERS.md#excel-on-a-self-hosted-runner), then
   dispatch the reference workflow once with the profile set.

## 🐧 Set up a class B runner

Only for a private repository whose minutes justify it.

1. 🔑 Enable Hyper-V.
2. 🔑 Create a generation 2 virtual machine with a current Ubuntu LTS release,
   a fixed amount of memory and a virtual disk of its own. Share no host
   folder with it.
3. In the guest, create a user for the runner without `sudo` rights. Install
   Git and what the jobs need, then register the runner from **Settings >
   Actions > Runners > New self-hosted runner**, Linux x64, with the label
   `k-ci`, and install it as a service with `svc.sh`.
4. Limit the guest's outbound connections to the GitHub hosts and the package
   registries the workflows use ([host
   isolation](../repo_governance/RUNNERS.md#host-isolation)).
5. 🔑 Set the virtual machine to start automatically with the computer.
6. Take a checkpoint of the clean, registered guest.
7. Set `CI_RUNNER_PROFILE` as [setting the
   profile](../repo_governance/RUNNERS.md#setting-the-profile) describes, and
   check the job summary of the next run: it names class B.

## 🔧 Maintenance

- **Runner application.** Leave its automatic update on. It updates itself
  when it is assigned a job, or within a week of a release. With automatic
  updates off, it must be updated within 63 days of a new version
  ([self-hosted runners
  reference](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)).
- **Windows, Office and the guest.** Let updates restart the computer outside
  the hours the runner should take work, then check that each runner is back
  online. In the guest, install updates, then replace the clean checkpoint
  with a new one.
- **Labels.** A runner's labels and the class labels of
  `.github/runner-classes.json` must match: change both together, or routed
  jobs wait for a runner that no longer exists. Custom labels are added and
  removed in **Settings > Actions > Runners** ([applying
  labels](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/apply-labels)).
- **Logs and disk.** The runner folder keeps its logs in `_diag` and the
  workspaces in `_work`. Delete old logs and workspaces while the runner is
  stopped, and keep enough free disk for a build.
- **Excel.** After an Office update, sign in as the runner's account and close
  any new first-run dialog.

## 👁️ Monitoring

The job token cannot list runners, so no workflow can watch them ([what the
job token can see](../repo_governance/RUNNERS.md#what-the-job-token-can-see)),
and a token that can would be a privileged credential. Watch them by hand:

- **Settings > Actions > Runners** shows each runner as idle, active or
  offline. That page needs administrator access to the repository.
- A job waiting for a runner says so in its run, and each routed job's summary
  names the class it ran on.
- After every Windows update or restart, check that each runner is online
  again.

## 🚑 Disaster recovery

- **Back to GitHub-hosted runners in one step:** delete `CI_RUNNER_PROFILE`,
  or set it to `GITHUB_HOSTED` ([setting the
  profile](../repo_governance/RUNNERS.md#setting-the-profile)). Then follow
  the [manual recovery](../repo_governance/RUNNERS.md#manual-recovery) for
  work already waiting. Excel work does not run until a class C runner is
  back.
- **Re-register a runner:** Remove the old registration with the removal
  command that **Settings > Actions > Runners** shows for it, or with **Force
  remove this runner** when the computer is out of reach ([removing
  runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/remove-runners)).
  Then register it again as in its set-up step. GitHub removes a runner by
  itself after 14 days without connecting, and an ephemeral one after 1 day
  ([removing
  runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/remove-runners)).
- **Rebuild the virtual machine:** apply the clean checkpoint, or recreate the
  guest from its set-up steps, then re-register its runner if GitHub has
  removed it.
- **A leftover Excel:** sign in to the runner's session and close it, as the
  [Excel rules](../repo_governance/RUNNERS.md#excel-on-a-self-hosted-runner)
  describe.
- **A lost or compromised computer:** remove its runners in **Settings >
  Actions > Runners**, set the profile to `GITHUB_HOSTED`, and change the
  password of the runner's account.

## 🔑 Steps that need administrator rights

| Step | Why | Without it |
| --- | --- | --- |
| Create the runner's local account | Creating a local account is an administrator task. | No class C runner: Excel work is recorded by hand ([INSTALLATION.md](../../INSTALLATION.md#-recording-an-excel-run)). |
| Create the machine lock's folder, if the account cannot | `%ProgramData%` may not let a standard account create folders. | Point every Excel job at a lock file in a folder the account owns. |
| Automatic sign-in | It stores the account's password on the computer. | Sign in by hand after each restart. |
| Enable Hyper-V and create the virtual machine | Windows features and Hyper-V management are administrator tasks. | No class B runner: Linux work stays GitHub-hosted. |
| Start the virtual machine with the computer | A Hyper-V setting. | Start it by hand after each restart. |
