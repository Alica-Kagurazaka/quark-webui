# Quark Pan web UI

A local web UI for Quark Pan (pan.quark.cn): open a share link (or the text Quark copies when sharing), browse it, save files to your drive, download them.
It needs Python 3.8+ (standard library only) and [aria2](https://aria2.github.io/) for downloads.

```
quark.bat               start the server and open http://127.0.0.1:18792 in your default browser
quark.bat fonts         optional: download IBM Plex into fonts\ (the page uses system fonts otherwise)
quark.bat check         byte-compile the Python files
```

`PYTHON`, `PORT`, `DOWNLOAD_DIR` and `ARIA2C` can be set in the environment. `python server.py` works too (`--no-browser` to not open a tab).

- **Font:** the system's own fonts. Optionally IBM Plex (SIL OFL 1.1): Plex Sans, Plex Sans SC for Chinese, and Plex Mono, self-hosted in `fonts/` (gitignored) once `quark.bat fonts` has run; delete `fonts/` to go back. `fonts.py` downloads them from npm (Fontsource, and IBM's own package for Sans SC), checks each package's checksum, and keeps only the split `.woff2` chunks of the weights used, so the browser loads just the chunks a page needs.
- **Login:** Quark has no API token, so this uses your login cookie, stored in `config.json` (gitignored). You don't need it to browse a share, only to save or download. To set it, log in at pan.quark.cn in your browser, then copy the `Cookie` request header of any request there (F12 → Network) into **Log in**. Quark re-issues the `__puus` cookie (valid 24 hours) on drive requests, and the server saves it into `config.json` as a browser would, so the pasted login stays current until Quark ends it. When Quark stops accepting it, the page shows a banner with **Log in again**.
- **Save destination:** shared items are saved into the folder shown after **Into** in the share panel. Click it to pick another folder, or make a new one. The choice is remembered per account in the browser.
- **My Drive:** new folder, rename, move to another folder, and delete (to Quark's recycle bin, after a confirmation). A filter box and the Name and Size column headings narrow and sort the open folder.
- **Download:** Quark only gives download links for files in your own drive. **Save & download** saves the selected items into the folder open in My Drive, then downloads them; **Download** in My Drive downloads ticked files and folders. A folder downloads every file inside it into matching subfolders of the download folder (up to 5000 files at a time).
  - Downloads go through [aria2](https://aria2.github.io/) (`winget install aria2.aria2`), which the server starts on first use and stops when it exits. The Downloads panel shows progress and can pause, resume, cancel and open the folder.
  - **Download settings** (the sliders button at the top) are saved in `settings.json` (gitignored): the download folder (your Downloads folder unless `DOWNLOAD_DIR` says otherwise), whether folders keep their structure, a folder per share, how many downloads run at once, connections per file, a speed limit, what to do when a file of that name is already there, a notification and opening the folder when downloads finish, and retries and timeouts. They apply to new downloads; the speed limit and how many run at once also change at once for downloads already running. **Browse…** opens Windows' folder dialog from the server (it needs Python's tkinter), as a web page cannot see paths on the computer.
  - The arrow beside **Save & download** downloads one batch to another folder, optionally in a folder named after the share, or adds it paused. Folders used there are offered again next time.
  - When a file of that name is already there, by default both are kept: the new one is saved as `name.1.ext`, `name.2.ext` and so on. A partial download of the same file is resumed instead. The settings can skip it or replace it instead.
  - Quark throttles each connection hard: one connection measured about 0.03 MB/s, while aria2 with 8 connections per file reached about 0.7 MB/s. 16 connections was not faster. aria2 also retries and resumes, so a dropped connection no longer fails the file.
  - Quark's download server name rotates between server groups every few minutes, and from some networks a whole group accepts connections but never answers. Before each download the server probes the current addresses, plus ones that worked before (saved in `servers.json`), with a 1-byte request, and tunnels aria2 to the fastest one that answers. TLS still runs end to end to Quark's host name. If nothing answers, aria2 tries on its own, and a download that fails before getting data is retried once. Failed downloads also have a Retry button.
  - Unfinished downloads are saved in `downloads.json` and come back after a server restart, paused ones still paused. Each comes back with a fresh link (Quark's links expire after some hours), and aria2 resumes the partial file. A paused download shows 0 B until it is resumed. A download that fails, for example on an expired link, is retried once with a fresh link, and has a Retry button.
  - Each finished download is checked against the CRC-64 that Quark's download server has for the file, and the panel shows **checksum OK**. A damaged file shows as failed, and its Retry button deletes it and downloads it again. If the checksum cannot be fetched the panel says the file was not checked. (The `md5` in Quark's API is not the file's MD5, so it is not used.) Stopping the server during a check skips it.
- The server listens on 127.0.0.1 only and rejects other Host headers and cross-site POSTs.

## License

MIT, see [LICENSE](LICENSE). IBM Plex, which `quark.bat fonts` can download into `fonts/` and is not part of this repository, is under the SIL Open Font License 1.1.
