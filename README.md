# Meeting recorder - employee kit

OBS Studio that records your meetings by itself and sends each recording to the company server.

## Set up (once per PC)
1. Needs Windows only. Python is bundled (`AutoRecord\python`) and there are no other packages, so nothing is downloaded.
2. Extract the zip to a short folder such as `C:\CustomOBS`. Close OBS if it is open.
3. Double-click `AutoRecord\Install-AutoRecord.bat`. At the end it shows the connection to OBS and to the server.

To undo: `AutoRecord\Remove-AutoRecord.bat`.

## What it does
- **Records** when an app or a browser tab has held the microphone for 4 seconds (Zoom, Teams, Google Meet, Bitrix24, WhatsApp, anything). **Stops** when the microphone has been free for 90 seconds. A recording you start or stop by hand in OBS is never touched; a stuck recording stops after 4 hours.
- **Sends** the recording to the server after the meeting (never during a call): to `upload_url` in `AutoRecord\obs_autorecord.json`. If the server or the network is down it tries again later, also after a restart.
- The local copy moves to `Recordings\uploaded` and is deleted after 3 days (`keep_uploaded_days`).
- Recordings contain the microphone and the PC's sound. The screen is recorded only if a Display Capture source is added in OBS.

## Settings (`AutoRecord\obs_autorecord.json`, copy `obs_autorecord.example.json` for all options)
`upload_url`, `upload_key`, `keep_uploaded_days` (0 = delete at once, -1 = keep), `upload_limit_kbps` (0 = no limit), `detect` (`"known"` = only known meeting apps), `extra_ignore_apps`.

## Check
`AutoRecord\python\python.exe AutoRecord\obs_autorecord.py --check` shows OBS, the server, and what is using the microphone.
`... --upload-now` sends the waiting recordings right away. Log: `%LOCALAPPDATA%\OBSAutoRecord\obs_autorecord.log`.

## Limits
Windows shows microphone use per app, not per tab: Chrome/Edge/Firefox count as one app, so any tab using the microphone starts a recording, and it stops after the last such tab is gone. A voice-search or dictation tab would also start it (add the app to `extra_ignore_apps`).
