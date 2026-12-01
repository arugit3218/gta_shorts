"""Automatic posting: connect a YouTube channel, upload approved clips, schedule them, check they went live.

- ``secrets``: logins in the macOS Keychain
- ``youtube``: Google sign-in and the YouTube API
- ``rules``:   what may be posted, text limits, when each clip goes out
- ``service``: jobs (create, cancel, retry, reschedule…)
- ``worker``:  the upload threads and the went-live check
"""
