# TickTick popups for Windows

Shows a popup when you complete tasks in TickTick (Windows app, web or phone):
points won, your balance, and how close the next reward is.

Install (needs Python 3.9+), from this folder:

    powershell -ExecutionPolicy Bypass -File install.ps1

Then in Task Rewards: **Settings → TickTick popups for Windows → Copy connection
code**. The program picks the code up from the clipboard, clears it, and stores
it encrypted for your Windows user in `%USERPROFILE%\TaskRewardsPopups`.

- TickTick has no plugins, so the program asks Task Rewards what was completed:
  every 5 seconds while TickTick is in front, otherwise every minute.
- The `⋯` on a popup: some or every task, sound, pause for today, quit.
  "Some" means high priority, tagged and Forfeit items, milestones, and small
  tasks added up in threes.
- Nothing pops up over full-screen apps or presentations.
- Remove it with `install.ps1 -Uninstall`.
