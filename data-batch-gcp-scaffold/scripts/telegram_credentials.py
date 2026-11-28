#!/usr/bin/env python3
"""Provision Telegram importer secrets and perform a one-time user login."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import tempfile
from getpass import getpass
from pathlib import Path

from google.cloud import secretmanager


SECRET_NAMES = {
    "channel-id": "face-telegram-channel-id",
    "api-id": "face-telegram-api-id",
    "api-hash": "face-telegram-api-hash",
    "session": "face-telegram-session",
}


def secret_name(project: str, key: str) -> str:
    return f"projects/{project}/secrets/{SECRET_NAMES[key]}"


def read_secret(client, project: str, key: str) -> str:
    name = secret_name(project, key) + "/versions/latest"
    return client.access_secret_version(request={"name": name}).payload.data.decode().strip()


def add_secret(client, project: str, key: str, value: str) -> str:
    response = client.add_secret_version(
        request={"parent": secret_name(project, key), "payload": {"data": value.encode()}}
    )
    return response.name.rsplit("/", 1)[-1]


def validate_inputs(channel_id: str, api_id: str, api_hash: str) -> None:
    parse_channel_ids(channel_id)
    if not api_id.isdecimal() or int(api_id) <= 0:
        raise ValueError("API ID must be a positive decimal number")
    if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise ValueError("API hash must be 32 hexadecimal characters")


def parse_channel_ids(value: str) -> list[int]:
    ids = []
    for raw in value.split(","):
        normalized = raw.strip().removeprefix("-100")
        if not normalized.isdecimal() or int(normalized) <= 0:
            raise ValueError("Channel IDs must be positive or -100 peer IDs")
        ident = int(normalized)
        if ident in ids:
            raise ValueError("Channel IDs must be distinct")
        ids.append(ident)
    return ids


def provision(project: str, source: Path) -> None:
    values = {key: (source / key).read_text().strip()
              for key in ("channel-id", "api-id", "api-hash")}
    validate_inputs(**{key.replace("-", "_"): value for key, value in values.items()})
    client = secretmanager.SecretManagerServiceClient()
    for key, value in values.items():
        version = add_secret(client, project, key, value)
        print(f"{SECRET_NAMES[key]}: version {version}")


async def resolve_channel(telegram, channel_id: int):
    async for dialog in telegram.iter_dialogs():
        if getattr(dialog.entity, "id", None) == channel_id and dialog.is_channel:
            return dialog.entity
    raise ValueError("The signed-in account cannot resolve the configured channel")


async def store_verified_session(telegram, secrets, project: str, channel_ids: list[int]) -> None:
    for channel_id in channel_ids:
        channel = await resolve_channel(telegram, channel_id)
        await telegram.get_messages(channel, limit=1)
    session = telegram.session.save()
    if not session:
        raise RuntimeError("Telegram did not return a reusable session")
    version = add_secret(secrets, project, "session", session)
    print(f"Verified channels {','.join(map(str,channel_ids))}; stored session version {version}")


async def login(project: str) -> None:
    from telethon import TelegramClient
    from telethon.errors import (PhoneCodeExpiredError, PhoneCodeInvalidError,
                                 SessionPasswordNeededError)
    from telethon.sessions import StringSession

    secrets = secretmanager.SecretManagerServiceClient()
    channel_ids = parse_channel_ids(read_secret(secrets, project, "channel-id"))
    api_id = int(read_secret(secrets, project, "api-id"))
    api_hash = read_secret(secrets, project, "api-hash")
    telegram = TelegramClient(StringSession(), api_id, api_hash, receive_updates=False)
    try:
        phone = input("Telegram account phone number (with country code): ").strip()
        if not phone:
            raise ValueError("A phone number is required")
        await telegram.connect()
        sent = await telegram.send_code_request(phone)
        delivery = type(sent.type).__name__
        if delivery == "SentCodeTypeApp":
            print("Telegram sent the code to the verified Telegram service chat in your signed-in app.")
        elif delivery == "SentCodeTypeEmailCode":
            print("Telegram sent the code to your account's login email.")
        elif delivery.startswith("SentCodeTypeSms"):
            print("Telegram selected SMS delivery for this request.")
        else:
            print(f"Telegram selected delivery method: {delivery}.")
        if delivery == "SentCodeTypeSetUpEmailRequired":
            raise RuntimeError("Telegram requires login email setup in an official app before this login")
        for attempt in range(3):
            code = getpass("Current Telegram sign-in code: ").strip()
            if not code:
                raise ValueError("No sign-in code was entered")
            try:
                await telegram.sign_in(phone=phone, code=code,
                                       phone_code_hash=sent.phone_code_hash)
                break
            except SessionPasswordNeededError:
                await telegram.sign_in(password=getpass("Telegram 2FA password: "))
                break
            except PhoneCodeInvalidError:
                if attempt == 2:
                    raise
                print("That code was rejected; enter the current code from the selected delivery method.")
            except PhoneCodeExpiredError as error:
                raise RuntimeError("The sign-in code expired; rerun login to request a new code") from error
        await store_verified_session(telegram, secrets, project, channel_ids)
    finally:
        await telegram.disconnect()


async def qr_login(project: str) -> None:
    """Authorize a user session from Telegram's in-app Devices QR scanner."""
    import qrcode
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError
    from telethon.sessions import StringSession

    secrets = secretmanager.SecretManagerServiceClient()
    channel_ids = parse_channel_ids(read_secret(secrets, project, "channel-id"))
    api_id = int(read_secret(secrets, project, "api-id"))
    api_hash = read_secret(secrets, project, "api-hash")
    telegram = TelegramClient(StringSession(), api_id, api_hash, receive_updates=True)
    try:
        await telegram.connect()
        qr = await telegram.qr_login()
        for attempt in range(8):
            if attempt:
                await qr.recreate()
            image = qrcode.QRCode(border=4)
            image.add_data(qr.url)
            image.make(fit=True)
            fd, filename = tempfile.mkstemp(prefix="telegram-login-",suffix=".png",dir="/dev/shm")
            os.close(fd)
            path = Path(filename)
            try:
                image.make_image(fill_color="black",back_color="white").save(path)
                print("In Telegram on your signed-in phone: Settings > Devices > Link Desktop Device.")
                print(f"Scan the QR image opened in Codespace, or open this file there: {path}")
                try:
                    subprocess.Popen(["code","--reuse-window",str(path)],
                                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                except FileNotFoundError:
                    print("Codespace image preview did not open automatically.")
                try:
                    await qr.wait()
                    break
                except SessionPasswordNeededError:
                    await telegram.sign_in(password=getpass("Telegram 2FA password: "))
                    break
                except asyncio.TimeoutError:
                    print("QR code expired; opening a new image.")
            finally:
                path.unlink(missing_ok=True)
        else:
            raise TimeoutError("QR login expired eight times; rerun when ready to scan")
        await store_verified_session(telegram, secrets, project, channel_ids)
    finally:
        await telegram.disconnect()


async def verify(project: str) -> None:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    secrets = secretmanager.SecretManagerServiceClient()
    channel_ids = parse_channel_ids(read_secret(secrets, project, "channel-id"))
    api_id = int(read_secret(secrets, project, "api-id"))
    api_hash = read_secret(secrets, project, "api-hash")
    session = read_secret(secrets, project, "session")
    telegram = TelegramClient(StringSession(session), api_id, api_hash, receive_updates=False)
    try:
        await telegram.connect()
        if not await telegram.is_user_authorized():
            raise RuntimeError("Stored Telegram user session is no longer authorized")
        for channel_id in channel_ids:
            channel = await resolve_channel(telegram, channel_id)
            latest = await telegram.get_messages(channel, limit=1)
            print(f"Verified channel {channel_id}; latest visible message ID: {latest[0].id if latest else 0}")
    finally:
        await telegram.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("provision", "login", "qr-login", "verify"))
    parser.add_argument("--project", default="teak-banner-dome")
    parser.add_argument("--input-dir", type=Path, default=Path(".secrets/telegram"))
    args = parser.parse_args()
    if args.command == "provision":
        provision(args.project, args.input_dir)
    elif args.command == "login":
        asyncio.run(login(args.project))
    elif args.command == "qr-login":
        asyncio.run(qr_login(args.project))
    else:
        asyncio.run(verify(args.project))


if __name__ == "__main__":
    main()
