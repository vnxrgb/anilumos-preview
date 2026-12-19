"""Opt-in real relay smoke test for AniLumos Watch Together (no user data)."""
import asyncio
import base64
import hashlib
import json
import os
import secrets
import statistics
import sys
import time
import uuid
from contextlib import AsyncExitStack

from coincurve import PrivateKey, PublicKeyXOnly
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from websockets.asyncio.client import connect

RELAYS = [
    "relay.primal.net", "nos.lol", "relay.damus.io",
    "relay.snort.social", "relay.nostr.net", "offchain.pub",
    "relay.ditto.pub", "relay.dreamith.to", "nostr.mom",
]
KIND = 21673
TIMEOUT = 6
PACING = 4.0

def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)

def event_for(key, tag, content):
    pub = key.public_key.format(compressed=True)[1:].hex()
    ts = int(time.time())
    tags = [["t", tag]]
    digest = hashlib.sha256(compact([0,pub,ts,KIND,tags,content]).encode()).digest()
    sig = key.sign_schnorr(digest, aux_randomness=os.urandom(32))
    return dict(id=digest.hex(),pubkey=pub,created_at=ts,kind=KIND,tags=tags,content=content,sig=sig.hex())

def valid_event(event, expected):
    if event != expected:
        return False
    digest = hashlib.sha256(compact([0,event["pubkey"],event["created_at"],event["kind"],event["tags"],event["content"]]).encode()).digest()
    return digest.hex() == event["id"] and PublicKeyXOnly(bytes.fromhex(event["pubkey"])).verify(bytes.fromhex(event["sig"]), digest)

def seal(key, tag, payload, prefix):
    iv = os.urandom(12)
    encrypted = AESGCM(key).encrypt(iv, compact(payload).encode(), tag.encode())
    return prefix + base64.b64encode(iv + encrypted).decode()

def unseal(key, tag, content):
    raw = base64.b64decode(content[3:])
    return json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], tag.encode()))

async def until(ws, matcher, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ("timeout", None)
        try:
            obj = json.loads(await asyncio.wait_for(ws.recv(), remaining))
        except asyncio.TimeoutError:
            return ("timeout", None)
        except Exception as e:
            return ("socket-error", type(e).__name__ + ": " + str(e)[:140])
        if not isinstance(obj, list) or not obj:
            continue
        if obj[0] == "CLOSED":
            return ("closed", str(obj[2:])[:140])
        if obj[0] == "AUTH":
            # AniLumos does not answer NIP-42 challenges. A challenge alone does not mean
            # anonymous reads or writes are prohibited; wait for CLOSED/OK/EVENT instead.
            print("Relay issued AUTH challenge; continuing anonymously", flush=True)
            continue
        if obj[0] == "NOTICE":
            # Not necessarily fatal, so continue and allow the relay to send OK or EVENT.
            continue
        result = matcher(obj)
        if result is not None:
            return result

async def subscribe(ws, sub, tag):
    await ws.send(compact(["REQ",sub,{"kinds":[KIND],"#t":[tag],"since":int(time.time())-30,"limit":0}]))
    return await until(ws, lambda x: ("eose",None) if x[:2] == ["EOSE",sub] else None, timeout=5)

async def probe(host):
    result = {"relay":host,"subscribed":False,"frames":[]}
    # Separate identities and fresh isolated tag/key for every relay.
    code = "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(8))
    tag = hashlib.sha256(("anilumos/watch-together/v2/tag/"+code).encode()).hexdigest()[:32]
    hello_key = hashlib.pbkdf2_hmac("sha256",code.encode(),b"anilumos/watch-together/v2/key",40000,dklen=32)
    data_key = os.urandom(32)
    host_key, guest_key = PrivateKey(), PrivateKey()
    host_pub=host_key.public_key.format(compressed=True)[1:].hex()
    guest_pub=guest_key.public_key.format(compressed=True)[1:].hex()
    nonce=str(uuid.uuid4())
    exchange=base64.urlsafe_b64encode(ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).decode().rstrip("=")
    try:
        async with AsyncExitStack() as stack:
            # Independent sockets, no AUTH or account: same public client behavior as AniLumos.
            first = await stack.enter_async_context(connect("wss://"+host,open_timeout=10,close_timeout=2,ping_interval=30,user_agent_header="AniLumos relay compatibility smoke test"))
            second = await stack.enter_async_context(connect("wss://"+host,open_timeout=10,close_timeout=2,ping_interval=30,user_agent_header="AniLumos relay compatibility smoke test"))
            subscriptions = await asyncio.gather(subscribe(first,"party-a",tag),subscribe(second,"party-b",tag))
            result["subscriptions"]=subscriptions
            if any(s[0] not in ("eose","timeout") for s in subscriptions):
                return result
            result["subscribed"]=all(s[0]=="eose" for s in subscriptions)
            if not result["subscribed"]:
                # App has an EOSE timeout fallback. Check real delivery anyway.
                result["note"]="EOSE missing; live delivery still tested"
            phases = [
                ("hello",False,True,{"anime":0,"nonce":nonce,"exchange":exchange}),
                ("welcome",True,False,{"recipient":guest_pub,"nonce":nonce,"episode":"1","members":2,"participants":["probe-host","probe-guest"],"memberIds":[host_pub,guest_pub]}),
                ("state",True,False,{"episode":"1","position":10000,"duration":1200000,"playing":True,"members":2,"participants":["probe-host","probe-guest"],"memberIds":[host_pub,guest_pub]}),
                ("chat",False,False,{"message":"relay compatibility probe"}),
                ("state",True,False,{"episode":"1","position":18000,"duration":1200000,"playing":True,"members":2,"participants":["probe-host","probe-guest"],"memberIds":[host_pub,guest_pub]}),
                ("control",False,False,{"controlAction":"pause","episode":"1","position":18000}),
                ("activity",True,False,{"message":"probe paused playback"}),
                ("bye",False,False,{})
            ]
            started=0
            seq={True:0,False:0}
            for typ, is_host, handshake, fields in phases:
                await asyncio.sleep(max(0,PACING-(time.monotonic()-started)))
                seq[is_host]+=1
                payload=dict(type=typ,anime=1,sequence=seq[is_host],timestamp=int(time.time()*1000),name="probe-host" if is_host else "probe-guest")
                payload.update(fields)
                key = hello_key if handshake else data_key
                content=seal(key,tag,payload,"h2:" if handshake else "p2:")
                event=event_for(host_key if is_host else guest_key,tag,content)
                sender,receiver=(first,second) if is_host else (second,first)
                sub="party-b" if is_host else "party-a"
                started=time.monotonic()
                await sender.send(compact(["EVENT",event]))
                def ack(x):
                    if len(x)>=4 and x[:2]==["OK",event["id"]]:
                        return ("accepted" if x[2] is True else "rejected",str(x[3])[:160])
                def delivery(x):
                    if len(x)>=3 and x[:2]==["EVENT",sub] and isinstance(x[2],dict) and x[2].get("id")==event["id"]:
                        try:
                            verified=valid_event(x[2],event) and unseal(key,tag,x[2]["content"])==payload
                        except Exception:
                            verified=False
                        return ("delivered" if verified else "invalid-delivery",round((time.monotonic()-started)*1000))
                a,b=await asyncio.gather(until(sender,ack),until(receiver,delivery))
                result["frames"].append({"type":typ,"ack":a[0],"detail":a[1],"delivery":b[0],"latency_ms":b[1] if b[0]=="delivered" else None})
                # Respect rejection / authentication / closed connections; don't hammer a relay.
                if a[0] in {"rejected","auth-required","closed","socket-error"} or b[0] in {"closed","socket-error","auth-required"}:
                    break
    except Exception as e:
        result["error"]=type(e).__name__+": "+str(e)[:180]
    return result

async def main():
    selected=sys.argv[1:] or RELAYS
    if not set(selected) <= set(RELAYS):
        raise ValueError("Unknown relay")
    results=await asyncio.gather(*(probe(h) for h in selected))
    lines=["| Relay | Accepted | Delivered | Median delivery | Result |","|---|---:|---:|---:|---|"]
    for r in results:
        frames=r["frames"]
        accepted=sum(f["ack"]=="accepted" for f in frames)
        delivered=sum(f["delivery"]=="delivered" for f in frames)
        lat=[f["latency_ms"] for f in frames if f["latency_ms"] is not None]
        status="PASS" if delivered==8 and accepted==8 else ("DELIVERED (ACK incomplete)" if delivered==8 else "INCOMPLETE")
        lines.append(f'| {r["relay"]} | {accepted}/8 | {delivered}/8 | {round(statistics.median(lat)) if lat else "—"} ms | {status} |')
        print("RELAY_RESULT "+compact(r),flush=True)
    summary="\n".join(lines)+"\n\nFresh identities, exact kind 21673, isolated tags, encrypted hello/room events, 4-second minimum pacing. No actual media, user data, or persistent messages. Runner region and relay policy may affect results.\n"
    print(summary,flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:
            f.write(summary)

if __name__=="__main__":
    asyncio.run(main())
