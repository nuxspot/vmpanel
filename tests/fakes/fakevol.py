#!/usr/bin/env python3
"""Simula lvm2 y zfs con archivos dispersos en /dev/<vg>/ y /dev/zvol/. Estricto con los argumentos."""
import json, os, shutil, sys
STATE = os.environ.get("FAKEVOL_STATE", "/tmp/fakevol.json")
LOG = os.environ.get("FAKEVOL_LOG", "/tmp/fakevol.log")
tool, args = os.path.basename(sys.argv[0]), sys.argv[1:]
open(LOG, "a").write(" ".join([tool] + args) + "\n")
st = json.load(open(STATE)) if os.path.exists(STATE) else {"lv": {}, "zfs": {}, "txg": 0}
def save(): json.dump(st, open(STATE, "w"))
def die(msg, code=5): print(msg, file=sys.stderr); sys.exit(code)
def mib(v):
    assert v.endswith("m"), f"tamaño sin m: {v}"; return int(v[:-1]) * 1024 * 1024
def lvpath(vg, lv): return f"/dev/{vg}/{lv}"
def take(flag, n=1):
    i = args.index(flag); v = args[i + 1:i + 1 + n]; del args[i:i + 1 + n]; return v[0] if n == 1 else v
def has(flag):
    if flag in args: args.remove(flag); return True
    return False

if tool == "udevadm":
    sys.exit(0)
if tool == "lvcreate":
    assert has("-y")
    name = take("-n")
    if has("-s"):
        skip = take("-k") if "-k" in args else "y"
        assert len(args) == 1 and "/" in args[0], args
        vg, origin = args[0].split("/")
        o = st["lv"].get(f"{vg}/{origin}") or die("origin missing")
        if not o["pool"]: die("thick snapshot needs -L")
        src = lvpath(vg, origin) if os.path.exists(lvpath(vg, origin)) else f"{STATE}.{vg}.{origin}"
        shutil.copyfile(src, lvpath(vg, name))
        st["lv"][f"{vg}/{name}"] = {"pool": o["pool"], "size": o["size"], "skip": skip == "y", "active": skip != "y"}
        if skip == "y": os.remove(lvpath(vg, name))  # inactivo: sin dispositivo
        else: pass
        if skip == "y": shutil.copyfile(src, f"{STATE}.{vg}.{name}")
        save(); sys.exit(0)
    if "-V" in args:
        size = mib(take("-V")); pool = take("--thinpool")
    else:
        assert take("-W") == "y"; size = mib(take("-L")); pool = None
    assert len(args) == 1, args
    vg = args[0]; os.makedirs(f"/dev/{vg}", exist_ok=True)
    if f"{vg}/{name}" in st["lv"]: die("exists")
    with open(lvpath(vg, name), "wb") as f:
        f.truncate(size)
        if not pool: f.write(b"VIEJO" * 1000)  # un LV normal puede traer datos de otro
    st["lv"][f"{vg}/{name}"] = {"pool": pool, "size": size, "skip": False, "active": True}; save(); sys.exit(0)
if tool == "lvs":
    opts = {}
    for f in ("--noheadings", "--nosuffix"): opts[f] = has(f)
    units = take("--units") if "--units" in args else None
    cols = take("-o") if "-o" in args else None
    assert len(args) == 1, args
    t = args[0]
    if "/" in t:
        lv = st["lv"].get(t) or die("not found")
        vals = {"lv_size": str(lv["size"]), "pool_lv": lv["pool"] or "", "data_percent": "12.50", "lv_name": t.split("/")[1]}
        if cols: print("  " + " ".join(vals[c] for c in cols.split(",")))
        sys.exit(0)
    assert cols == "lv_name"
    for k in st["lv"]:
        if k.startswith(t + "/"): print("  " + k.split("/")[1])
    sys.exit(0)
if tool == "lvremove":
    assert has("-y") and len(args) == 1
    lv = st["lv"].pop(args[0], None) or die("not found")
    vg, n = args[0].split("/")
    for p in (lvpath(vg, n), f"{STATE}.{vg}.{n}"):
        if os.path.exists(p): os.remove(p)
    save(); sys.exit(0)
if tool == "lvextend":
    size = mib(take("-L")); t = args[0]; lv = st["lv"][t]; assert size >= lv["size"]
    os.truncate(lvpath(*t.split("/")), size); lv["size"] = size; save(); sys.exit(0)
if tool == "lvrename":
    vg, a, b = args; st["lv"][f"{vg}/{b}"] = st["lv"].pop(f"{vg}/{a}"); os.rename(lvpath(vg, a), lvpath(vg, b)); save(); sys.exit(0)
if tool == "lvchange":
    assert take("-a") == "y"; t = args[0]; lv = st["lv"][t]
    vg, n = t.split("/")
    if not os.path.exists(lvpath(vg, n)): shutil.copyfile(f"{STATE}.{vg}.{n}", lvpath(vg, n))
    lv["active"] = True; save(); sys.exit(0)
if tool == "vgs":
    print("  10737418240 5368709120"); sys.exit(0)

if tool == "zfs":
    cmd = args.pop(0); Z = st["zfs"]
    def zp(n): return "/dev/zvol/" + n
    if cmd == "create":
        assert has("-s"); size = int(take("-V")); assert take("-o") == "volmode=dev"; n = args[0]
        if n in Z: die("exists")
        os.makedirs(os.path.dirname(zp(n)), exist_ok=True); open(zp(n), "wb").truncate(size)
        Z[n] = {"size": size, "snaps": []}; save(); sys.exit(0)
    if cmd == "list":
        assert has("-H")
        if "-t" in args:
            assert take("-t") == "snapshot" and take("-d") == "1" and take("-s") == "createtxg" and take("-o") == "name"
            n = args[0]; (n in Z) or die("not found", 1)
            for s in Z[n]["snaps"]: print(f"{n}@{s}")
            sys.exit(0)
        assert take("-o") == "name"; n = args[0]
        sys.exit(0 if n in Z else 1)
    if cmd == "get":
        assert take("-Hp") is None if False else True
        assert has("-Hp") and take("-o") == "value"; prop, n = args
        if prop == "volsize": print(Z[n]["size"])
        else: print("1000000000\n50000000000")
        sys.exit(0)
    if cmd == "set":
        k, v = args[0].split("="); n = args[1]; size = int(v); assert size >= Z[n]["size"]
        os.truncate(zp(n), size); Z[n]["size"] = size; save(); sys.exit(0)
    if cmd == "destroy":
        r = has("-r"); n = args[0]
        if "@" in n:
            ds, s = n.split("@"); Z[ds]["snaps"].remove(s); os.remove(f"{STATE}.zfs.{ds.replace('/', '_')}@{s}"); save(); sys.exit(0)
        if Z[n]["snaps"] and not r: die("has snapshots")
        for s in Z[n]["snaps"]: os.remove(f"{STATE}.zfs.{n.replace('/', '_')}@{s}")
        os.remove(zp(n)); del Z[n]; save(); sys.exit(0)
    if cmd == "rename":
        a, b = args; Z[b] = Z.pop(a); os.rename(zp(a), zp(b))
        for s in Z[b]["snaps"]: os.rename(f"{STATE}.zfs.{a.replace('/', '_')}@{s}", f"{STATE}.zfs.{b.replace('/', '_')}@{s}")
        save(); sys.exit(0)
    if cmd == "snapshot":
        n, s = args[0].split("@"); shutil.copyfile(zp(n), f"{STATE}.zfs.{n.replace('/', '_')}@{s}"); Z[n]["snaps"].append(s); save(); sys.exit(0)
    if cmd == "rollback":
        assert has("-r"); n, s = args[0].split("@"); snaps = Z[n]["snaps"]; i = snaps.index(s)
        for later in snaps[i + 1:]: os.remove(f"{STATE}.zfs.{n.replace('/', '_')}@{later}")
        Z[n]["snaps"] = snaps[:i + 1]; shutil.copyfile(f"{STATE}.zfs.{n.replace('/', '_')}@{s}", zp(n)); save(); sys.exit(0)
die(f"no simulado: {tool} {args}")
