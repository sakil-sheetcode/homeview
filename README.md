# HomeView

A private home camera for Windows. Watch live video, listen, and get motion alerts
on your phone from anywhere, without exposing the camera to the public internet.

| Live view | Motion |
|---|---|
| ![Live view](docs/live.png) | ![Motion page](docs/motion.png) |

*Screenshots use a generated test picture, not a real camera.*

## Features

- Live video in three qualities, from 360p at 5 fps to 1080p at 15 fps
- Pinch, double-tap and drag zoom, up to 6x
- Live listening with Opus audio
- Motion detection with H.264 clips, optional AAC sound and text-only phone alerts
- Motion schedule by time and day, including overnight
- Starts with Windows, before anyone signs in

## How it works

- **Server:** Python and aiohttp. One capture thread is shared by all viewers.
- **Video:** JPEG frames over a WebSocket. The phone confirms each frame before the
  next is sent, so a slow connection skips frames instead of falling behind.
- **Motion:** OpenCV compares each frame with a running background. Sudden changes
  across the whole picture, such as a light switching on, are ignored.
- **Access:** the server listens only on localhost. Tailscale Serve provides HTTPS
  to the owner's own devices.

## Privacy and security

- The camera is on only while someone watches or motion detection is on. The
  microphone is on only while someone listens, or while motion detection runs with
  **Record sound** turned on (it is off by default).
- Live listening is never saved. Clips stay on the PC and old ones are deleted.
- Passwords are hashed with scrypt, and repeated wrong guesses are locked out.
- At boot it runs as the restricted Local Service account, without admin rights.
- Alerts contain only a short message and the time, never pictures.

Use it only in your own space, and tell people who may be seen or heard.

Built with help from Claude Code.

## Setup

1. In PowerShell, in this folder:
   `powershell -ExecutionPolicy Bypass -File .\setup.ps1`
   It asks for a password, starts the server and adds it to Windows startup.
2. Open http://localhost:8088 on the PC to test.
3. Install Tailscale on the PC (`winget install Tailscale.Tailscale`) and on the
   phone, and sign in to the same account on both.
4. On the PC, run `tailscale serve --bg 8088`. If it prints a link asking you to
   enable HTTPS, open it, approve, and run the command again.
5. Open the `https://...ts.net` address it prints on your phone.

## Start before Windows sign-in

In PowerShell opened as administrator, in this folder:

    powershell -ExecutionPolicy Bypass -File .\boot.ps1
    & "C:\Program Files\Tailscale\tailscale.exe" set --unattended

Then run `stop.ps1 -Uninstall` once to remove the sign-in shortcut, and restart.
The server runs as the restricted Local Service account. Undo with
`boot.ps1 -Remove`. To recover from a power cut, also enable "Restore on AC
Power Loss" in the BIOS.

Use `tailscale serve`, not `tailscale funnel`: funnel makes the page public.

## Video quality

Pick it at the top right of the live page. Each phone remembers its own choice.
Data saver is 360p at 5 fps, Standard is 720p, and Full HD is 1080p. Full HD is
sharper when zoomed but uses far more data. Motion clips are always full size.

## Listening

Tap **Listen** on the live page to hear the camera's microphone, and tap again to
stop. It is off each time you open the page and stops when you leave it. Live
listening is never saved. It uses about 15 MB per
hour. To choose another microphone, set `microphone` in `config.json` to part of
its name. Anyone who may be heard should know about it and agree.

## Zoom

Pinch, double-tap or use + and − on the live page (up to 6×), then drag to move.
Zoom is digital: it enlarges the picture and doesn't change recordings or saved photos.

## Motion, clips and alerts

Tap **Motion** on the live page. Detection starts 30 seconds after you turn it on,
keeps the camera on, and stays on after a restart. Each event saves a photo and a
clip in `data\media`. Clips are deleted after 14 days or past 5 GB, oldest first.

Choose **Scheduled** to run it only between set times on chosen days, using the PC's
clock. A period such as 22:00 to 06:00 ends the next day.

Turn on **Record sound** to add sound to clips. The microphone then stays on while
motion detection runs, so a clip can include the seconds before the movement; sound
is saved only in clips. Recording conversations without consent is illegal in many
places, so tell everyone who may be heard.

Alerts use the free ntfy app: turn on alerts, then subscribe in the app to the topic
shown. Only the text and time go through ntfy.sh, never pictures. Anyone who knows
the topic can read or send alerts, so keep it private.

Optional `config.json` settings: `arm_delay`, `clip_before`, `clip_after`,
`clip_max`, `alert_cooldown` (seconds), `keep_days`, `keep_gb`.

## Managing it

- Change password and sign out all phones: run `setup.ps1` again
- Start: `schtasks /run /tn "HomeView"` (with boot start)
- Stop: `powershell -ExecutionPolicy Bypass -File .\stop.ps1`
- Stop and remove from sign-in startup: add `-Uninstall` to that command
- Logins and camera on/off times: `logs\camera.log`
- Optional settings in `config.json`: `camera_index`, `width`, `height`, `fps`,
  `jpeg_quality`, `port`. Restart afterwards.

Without boot start, the server starts at Windows sign-in. The PC must not sleep.
Tell people who share the space that there is a camera.
