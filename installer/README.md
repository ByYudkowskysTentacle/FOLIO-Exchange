# Windows installer

The installer sets up FOLIO-Exchange on a Windows 10 or 11 PC, or updates it. It is a short wizard in a console window: it asks for an install folder and a site name, installs the program and its desktop app, puts a shortcut to the app on the desktop, offers to set up scheduled runs and opens the app. You connect to FOLIO and add vendor feeds in the app, which also tells you when a new version of FOLIO-Exchange is out. The installer itself never asks for, reads or stores a password. It adds nothing to PATH and writes nothing to the registry, though Python's own installer does both if you let the installer add Python.

## What it does

1. **Finds Python** 3.10 or newer. If there is none, it offers to install Python 3.12 with winget (the Windows Package Manager), for your Windows user only, so that needs no administrator rights either. Without winget, it points you to python.org. The Microsoft Store version of Python is passed over, because Windows keeps the files it makes in a hidden private folder. The desktop app needs the 64-bit Python from python.org, which is what winget installs (see [Without the desktop app](#without-the-desktop-app)).
2. **Asks two questions.** Press Enter to keep the suggestion in [brackets].
   - The install folder, by default `%LOCALAPPDATA%\FOLIO-Exchange` (for example `C:\Users\you\AppData\Local\FOLIO-Exchange`). It warns you if the folder is inside OneDrive or Dropbox: syncing breaks the cache and lock files that FOLIO-Exchange keeps while it works.
   - A short name for your library's site, by default `mylibrary`: up to 40 letters, digits and hyphens, starting with a letter or digit.
3. **Installs FOLIO-Exchange and its desktop app** in `<install folder>\program`, a Python environment of its own. It downloads FOLIO-Exchange from GitHub as a zip file, so Git is not needed. If FOLIO-Exchange is already there, it updates it. The parts FOLIO-Exchange needs are installed at the versions it was tested with, from the `constraints.txt` in the copy being installed, and for a download from GitHub the installer shows which commit it is installing (`This is commit …`, and again on the `Installed:` or `Updated:` line). The desktop app comes next, the same way, with Qt (PySide6): a download of about 85 MB, and about 220 MB once installed. If that fails, FOLIO-Exchange is installed all the same, without the app.
4. **Makes a shortcut**, `FOLIO-Exchange (<name>)`, on your desktop. Double-click it to open the app, in a window of its own. The FOLIO-Exchange page is still there: in the app, use **Open in the browser page** (Ctrl+B). An install from before the app had a launcher, `FOLIO-Exchange (<name>).cmd`, that opened the page; the shortcut replaces it.
5. **Offers to set up scheduled runs**: Windows then starts FOLIO-Exchange every hour to run the feeds that are due. Windows asks for your Windows password for this, so the runs also happen when nobody is signed in. You can say no and do it later. If the runs stop (the PC asleep, or a changed Windows password), the page's Connection view warns after two hours; a heartbeat monitor can also email you (see step 5 of [From dry run to first delivery](../docs/dry-run.md#from-dry-run-to-first-delivery)).
6. **Opens the app.** It asks for the FOLIO connection – the API address, the tenant id, a user name and its password – and is also where you add vendor feeds and their passwords.

At the end it lists where everything is, and anything still to do.

| What | Where |
| --- | --- |
| The program and the desktop app | `<install folder>\program` |
| Your library's site: settings, feeds, run history, cache, the files built for vendors, logs | `<install folder>\<name>` |
| The shortcut | `FOLIO-Exchange (<name>)` on your desktop (without the app, the launcher `FOLIO-Exchange (<name>).cmd`) |
| The scheduled task | Task Scheduler, named `FOLIO-Exchange (<name>)` |
| Passwords | Windows Credential Manager, in entries whose names contain `folio-exchange/` |

## Install

You need a Windows 10 or 11 PC that can reach github.com and codeload.github.com (where GitHub serves the zip), and pypi.org and files.pythonhosted.org (the parts FOLIO-Exchange needs, Qt among them). To use FOLIO-Exchange it must also reach your FOLIO API and the vendor's SFTP server. You do not need administrator rights, for FOLIO-Exchange or for the Python the installer can add. Install it signed in to Windows as the person who will use FOLIO-Exchange: the program, the saved passwords and the scheduled task all belong to that Windows user.

1. Download the installer: either the two files `install.cmd` and `install.ps1` from this folder, into the same folder on your PC, or the whole repository as a zip (**Code > Download ZIP** on the repository's GitHub page).
2. If you downloaded the zip, extract it (right-click it, then **Extract All**). `install.cmd` does not work from inside the zip.
3. Open the `installer` folder and double-click `install.cmd`. If Windows warns that the file came from the internet, choose **Run** (or **More info**, then **Run anyway**).
4. Answer the questions. At the end the window stays open so you can read the summary; press a key to close it.

### What the installer checks

The installer doesn't check the project's signature. It downloads FOLIO-Exchange from GitHub over https and trusts what GitHub sends, so anyone who took over the project's GitHub account could change what a new install, or a run of the installer to update, gets. Only the update from inside the app (**Install X.Y.Z…** under Options) checks that a release was signed with the project's own key before installing it.

### For IT staff

The same script runs without questions:

```
powershell -ExecutionPolicy Bypass -File install.ps1 -Yes -SiteName mylibrary
```

`-Yes` accepts every default. That includes installing Python 3.12 with winget when no usable Python is found, and setting up scheduled runs, for which Windows still asks for the user's Windows password in the console. For a fully unattended install add `-NoSchedule -NoStart`, and set up the scheduled runs later, as the user, with the command the installer prints. Run the installer as the Windows user who will use FOLIO-Exchange, not as a separate administrator account. Started with `-NonInteractive` and without `-Yes`, as some deployment tools do, it takes the suggested folder and name and answers no to every yes/no question, so it installs no Python and sets up no scheduled runs.

Exit codes: `0` when everything is done; `1` when the installer stopped; `2` when FOLIO-Exchange is installed but a step failed and is still to do (listed at the end of the output), such as adding the desktop app. A step you skip, such as scheduled runs, still ends with `0`.

### Without the desktop app

The app needs Qt, which works with the 64-bit Python from python.org (the one winget installs). Anaconda's Python can't load it, and there's no Qt for a 32-bit Python or for a Python newer than the Qt in `constraints.txt` supports. With such a Python, or when Qt can't be downloaded, the installer goes on without the app: the desktop gets a launcher, `FOLIO-Exchange (<name>).cmd`, that opens the FOLIO-Exchange page in your browser, and the summary says the app isn't installed. Everything else works the same, but only the app tells you when a new version is out.

For safety the page opens only from that launcher, through a link that works once: typing its address or using a bookmark shows a page saying to use the launcher. If you close the browser, double-click the launcher again; the black window that is still running opens the page.

To add the app later, run the installer again if Qt couldn't be downloaded. If the Python was the problem, install Python 3.12 from python.org, delete the folder `<install folder>\program` (it holds only the program, so the site's settings, feeds and history are kept), and run the installer again: it makes the program folder afresh with the new Python.

## Parameters

| Parameter | What it does |
| --- | --- |
| `-InstallDir <folder>` | The install folder. Default: `%LOCALAPPDATA%\FOLIO-Exchange`. |
| `-SiteName <name>` | The site's short name: up to 40 letters, digits and hyphens, starting with a letter or digit. Default: `mylibrary`. |
| `-Source <url or path>` | Install from somewhere else: a URL that pip understands (a zip, or `git+https://...`, which needs Git) or a local folder or archive. Default: the `main` branch on GitHub, as a zip. |
| `-Ref <branch or tag>` | Install this branch or tag of the GitHub repository instead of `main`. Not together with `-Source`. A copy from before `constraints.txt` existed installs with a warning, taking the newest versions of the parts it needs. |
| `-LauncherFolder <folder>` | Put the shortcut (or, without the app, the launcher) in this folder instead of on the desktop. |
| `-NoStart` | Do not open the app (or the page) at the end. |
| `-NoSchedule` | Do not set up scheduled runs, and do not ask about them. |
| `-Yes` | Accept every default without asking. Without it, when nobody can answer (no console), every yes/no question is answered no. |

`Get-Help .\install.ps1 -Full` shows the same in PowerShell. With `install.cmd`, put the parameters after it, for example `install.cmd -SiteName main-campus`.

## Update

Run the installer again and give the same install folder and site name. Run this way it installs the newest `main`. To install the release that Options names under Updates, open a command window in the installer's folder and run `install.cmd -Ref v0.3.0`, with that release's version. It replaces the program in `<install folder>\program` and keeps everything else: the site's settings, feeds, run history and cache, the passwords in Credential Manager, and the scheduled task, which still points at the same program. An install from before the installer added the desktop app gets the app now, and its shortcut replaces the launcher on the desktop.

With the app, an update can also come from the app itself: when a signed release is out, Options offers **Install X.Y.Z…** under Updates, which updates the program folder in place ([how it works](../docs/updates-inplace.md)). Unlike the installer, it checks the release's signature first (see [What the installer checks](#what-the-installer-checks)).

Close the desktop app and the page's black window first, quit the tray (right-click the FOLIO-Exchange icon in the taskbar's notification area, then **Quit the tray**), and choose a time when no run is due. If FOLIO-Exchange is still running from that folder, the installer says so and asks before it goes on.

## Uninstall

1. Close the page's black window and the desktop app, if they are open, and quit the tray (right-click its icon, then **Quit the tray**). If the tray starts when you sign in, first untick **Start the tray when I sign in to Windows** under Options in the app.
2. If scheduled runs were set up, remove the task, in PowerShell or Command Prompt, with your site's name in place of `mylibrary`:

   ```
   schtasks /Delete /TN "FOLIO-Exchange (mylibrary)"
   ```

3. Delete the shortcut, `FOLIO-Exchange (<name>)`, or the launcher, `FOLIO-Exchange (<name>).cmd`, from your desktop.
4. Delete the install folder, by default `%LOCALAPPDATA%\FOLIO-Exchange`. This also deletes the site: its settings, run history, cache and the files built for vendors. Copy anything you want to keep first.
5. Delete the app's own folders: `%APPDATA%\FOLIO-Exchange` (its preferences and recent sites) and, if the install folder was elsewhere, `%LOCALAPPDATA%\FOLIO-Exchange\.app` (the tray's list of sites and its log).
6. Remove the saved passwords: open **Credential Manager** from the Start menu, choose **Windows Credentials**, and remove each entry whose name contains `folio-exchange/` (some start with a user name, such as `fx_reader@mytenant@folio-exchange/folio`).

Python stays installed; remove it in **Settings > Apps** if nothing else needs it.

## If something goes wrong

| Problem | What to do |
| --- | --- |
| No Python was found | Let the installer install it with winget, or install Python 3.10 or newer from python.org, then run the installer again. |
| FOLIO-Exchange could not be downloaded | The PC cannot reach github.com, codeload.github.com, pypi.org or files.pythonhosted.org. Ask IT whether a firewall or proxy blocks them; pip uses a proxy set in the `HTTPS_PROXY` environment variable. |
| pip mentions a path that is too long | Choose a shorter install folder in your own profile, such as `%USERPROFILE%\FOLIO-Exchange`. Avoid one such as `C:\FOLIO-Exchange`: every user of the PC can change it, and `folio-exchange check` warns about that. |
| FOLIO-Exchange is running | Close the desktop app and the page's black window, quit the tray, wait for any run to finish, then run the installer again. |
| The desktop app could not be added, or Qt does not load | FOLIO-Exchange works without it, through the page. See [Without the desktop app](#without-the-desktop-app) for why and how to add it. |
| The shortcut, the launcher or scheduled runs could not be set up | The installer prints the command that does it; run it later in PowerShell. FOLIO-Exchange is installed either way. |
| The page says to open it from FOLIO-Exchange | In the desktop app, use **Open in the browser page** (Ctrl+B). Without the app, double-click the launcher; if that does not open it, close the black window (Ctrl+C) and double-click the launcher again. |
| The browser cannot find the page's address (it ends in `.localhost`) | Use Chrome, Edge or Firefox, which send `.localhost` addresses to this computer themselves. If a proxy is set, ask IT to let `*.localhost` bypass it. |
| The black window says port 8765 is in use by something that is not this site's page | The page has moved to another port; open it only from the links in that window. If you did not expect it, ask IT what else holds port 8765. |
| Scheduled runs stopped after a Windows password change | The task still holds the old password. Register it again in PowerShell with `& "<install folder>\program\Scripts\folio-exchange.exe" -s "<install folder>\<name>" schedule --register`; Windows asks for the new password. |
