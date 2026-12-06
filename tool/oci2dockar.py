#!/usr/bin/env python3
"""OCI 布局镜像 tar → docker-archive 格式转换（UGOS docker 20.10 可 load）。

背景：docker 28+ 开启 containerd image store 后 `docker save` 输出 OCI 布局
（index.json + blobs/sha256/…，无 manifest.json）。UGOS 的 docker 20.10
无法 load，表现为应用"已安装但无容器"。本脚本转成经典 docker-archive：
  <cfgsha>.json + <layersha>/layer.tar + manifest.json [{Config,RepoTags,Layers}]

用法：python3 oci2dockar.py <oci.tar> <out.tar> [repo:tag]
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    src, dst = sys.argv[1], sys.argv[2]
    tag = sys.argv[3] if len(sys.argv) > 3 else "imported:latest"

    work = dst + ".work"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)

    print(f"[1/5] extract {src}")
    with tarfile.open(src) as tf:
        tf.extractall(work)

    blobs = os.path.join(work, "blobs", "sha256")

    def blob_path(digest: str) -> str:
        assert digest.startswith("sha256:"), digest
        return os.path.join(blobs, digest.split(":", 1)[1])

    with open(os.path.join(work, "index.json"), encoding="utf-8") as f:
        index = json.load(f)
    mdesc = index["manifests"][0]
    mdigest = mdesc["digest"].split(":", 1)[1]
    with open(os.path.join(blobs, mdigest), encoding="utf-8") as f:
        manifest = json.load(f)

    cfg_digest = manifest["config"]["digest"]
    cfg_sha = cfg_digest.split(":", 1)[1]
    shutil.copyfile(blob_path(cfg_digest), os.path.join(work, cfg_sha + ".json"))
    print(f"[2/5] config {cfg_sha[:12]}…")

    layers = []
    for i, layer in enumerate(manifest["layers"], 1):
        d = layer["digest"]
        sha = d.split(":", 1)[1]
        ldir = os.path.join(work, sha)
        os.makedirs(ldir, exist_ok=True)
        src_blob = blob_path(d)
        out_tar = os.path.join(ldir, "layer.tar")
        mt = layer.get("mediaType", "")
        with open(src_blob, "rb") as f:
            magic = f.read(4)
        print(f"[3/5] layer {i}/{len(manifest['layers'])} {sha[:12]}… {mt}")
        if magic[:2] == b"\x1f\x8b" or "gzip" in mt:
            subprocess.run(["pigz", "-dc", src_blob], stdout=open(out_tar, "wb"), check=True) \
                if shutil.which("pigz") else \
                subprocess.run(["gzip", "-dc", src_blob], stdout=open(out_tar, "wb"), check=True)
        elif magic == b"\x28\xb5\x2f\xfd" or "zstd" in mt:
            subprocess.run(["zstd", "-dc", src_blob], stdout=open(out_tar, "wb"), check=True)
        else:
            shutil.copyfile(src_blob, out_tar)
        layers.append(sha + "/layer.tar")

    docker_manifest = [{"Config": cfg_sha + ".json", "RepoTags": [tag], "Layers": layers}]
    with open(os.path.join(work, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(docker_manifest, f, indent=2)

    repos = {tag.split(":")[0]: {tag.split(":")[-1]: layers[-1] if layers else ""}}
    with open(os.path.join(work, "repositories"), "w", encoding="utf-8") as f:
        json.dump(repos, f, indent=2)

    print(f"[4/5] write {dst}")
    names = ["manifest.json", "repositories", cfg_sha + ".json"] + [l.split("/")[0] for l in layers]
    with tarfile.open(dst, "w") as tf:
        for n in names:
            tf.add(os.path.join(work, n), arcname=n)

    print(f"[5/5] done: {dst} ({os.path.getsize(dst) / 1e9:.2f} GB), tag={tag}")
    shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
