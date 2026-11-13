# Telegram one-time login

Run this in the ThunderCloud Codespace terminal:

```bash
cd /workspaces/ThunderCloud
PYTHONPATH=/tmp/telegram-bootstrap python3 data-batch-gcp-scaffold/scripts/telegram_credentials.py login
```

Enter your Telegram account phone number with country code. The script now reports Telegram's selected code delivery method. If it says **Telegram app**, open the verified **Telegram** service chat on a device where you are already signed in; account login codes do not appear in the separate **Verification Codes** chat. Enter the current code and any 2FA password in the Codespace terminal only. The script does not print or save them locally. Success prints `Verified channel 4465483202; stored session version ...` and stores the reusable user session in Google Secret Manager.

If Telegram does not deliver a usable code, authorize from your signed-in Telegram app by scanning a QR image that opens in the Codespace editor:

```bash
cd /workspaces/ThunderCloud
PYTHONPATH=/tmp/telegram-bootstrap python3 data-batch-gcp-scaffold/scripts/telegram_credentials.py qr-login
```

In the Telegram app, open **Settings → Devices → Link Desktop Device** and scan the black-on-white QR image in the Codespace editor. You do not need to open web.telegram; that app instruction also applies to this QR login. If the image preview does not open, the terminal prints its temporary `/dev/shm/telegram-login-...png` path; open that path in the Codespace editor. The script refreshes expired codes and removes each temporary image. Enter your 2FA password in the terminal if asked. This stores the reusable user session after channel access is verified.

After login, confirm the saved session can still read the channel:

```bash
cd /workspaces/ThunderCloud
PYTHONPATH=/tmp/telegram-bootstrap python3 data-batch-gcp-scaffold/scripts/telegram_credentials.py verify
```
