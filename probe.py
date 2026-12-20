#!/usr/bin/env python3
"""Probe: what does the send_chat acknowledgement actually contain,
for a text-modality send vs a voice-modality send with the device hint?
Prints only key names and whitelisted id fields -- never tokens."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import musegadget
from musegadget import config, identity, muse_api, server_hosts, tls
from musegadget.link_client import DeviceDescription, LinkSession
from musegadget.service import select_vm

CHAT_ID = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "chat_id.txt")).read().strip()
SHOW = ("message_id", "reply_to_message_id", "session_id", "is_thread", "ok", "status")


def describe(resp, label):
    print(f"--- {label} ---")
    print("top keys:", sorted(resp.keys()) if isinstance(resp, dict) else type(resp))
    result = resp.get("result", resp) if isinstance(resp, dict) else {}
    if isinstance(result, dict):
        print("result keys:", sorted(result.keys()))
        for key in SHOW:
            if key in result:
                print(f"  {key} = {result[key]!r}")


async def main():
    tls.client_context()
    pairing = config.load_json(config.PAIRING_FILE)
    ident = identity.load_or_create()
    node_id = ident.paired_node_id(pairing)
    owner = config.pairing_owner(pairing)
    api = muse_api.api_root(pairing.get("api_url_v2", ""))
    vms, status = await asyncio.to_thread(
        muse_api.fetch_vms_with_status, pairing["access_token"], api)
    vm = select_vm(vms, pairing.get("preferred_vm_id"))
    session = LinkSession(
        noise_host=server_hosts.noise_host(pairing.get("noise_host")),
        vm_id=muse_api.vm_session_id(vm),
        vm_auth_token=vm["vm_auth_token"],
        register_device=False,
        device=DeviceDescription(node_id, "Desk companion probe", musegadget.__version__, {}),
        run_command=lambda *unused: {"ok": False, "error": "unsupported command"},
        owner_guard=lambda: config.pairing_is(owner),
    )
    stop = asyncio.Event()
    task = asyncio.ensure_future(session.run(stop))
    try:
        await session.wait_transport_ready(30)
        resp1 = await session.send_chat("Probe one, a test, please ignore.", CHAT_ID)
        describe(resp1, "text modality, no device hint")
        resp2 = await session.send_chat("Probe two, a test, please ignore.", CHAT_ID,
                                        output_modality="voice", device="mcu-wearable")
        describe(resp2, "voice modality + mcu-wearable hint")
    finally:
        stop.set()
        try:
            await asyncio.wait_for(task, 3)
        except Exception:
            task.cancel()


asyncio.run(main())
