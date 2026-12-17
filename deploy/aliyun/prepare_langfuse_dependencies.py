import hashlib,json,urllib.request
from pathlib import Path
pins={"backoff":"2.2.1","googleapis-common-protos":"1.76.0","langfuse":"5.3.0",
      "opentelemetry-api":"1.46.2","opentelemetry-exporter-http-transport":"0.67b2",
      "opentelemetry-exporter-otlp-common":"0.67b2",
      "opentelemetry-exporter-otlp-proto-common":"1.46.2",
      "opentelemetry-exporter-otlp-proto-http":"1.46.2",
      "opentelemetry-proto":"1.46.2","opentelemetry-sdk":"1.46.2",
      "opentelemetry-semantic-conventions":"0.67b2","wrapt":"2.5.2"}
folder=Path(".runtime/langfuse/dependencies")
folder.mkdir(exist_ok=True)
manifest=[]
for name,version in pins.items():
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json",timeout=30) as r:
        data=json.load(r)
    files=[f for f in data["urls"] if f["filename"].endswith("py3-none-any.whl")]
    if not files:
        files=[f for f in data["urls"] if "cp313-cp313-" in f["filename"] and
               "manylinux" in f["filename"] and "x86_64" in f["filename"] and
               ("manylinux_2_17" in f["filename"] or "manylinux_2_5" in f["filename"])]
    assert files,name
    file=files[0]
    target=folder/file["filename"]
    if not target.exists():
        with urllib.request.urlopen(file["url"],timeout=60) as r: target.write_bytes(r.read())
    sha=hashlib.sha256(target.read_bytes()).hexdigest()
    assert sha==file["digests"]["sha256"]
    manifest.append(dict(name=name,version=version,filename=target.name,sha256=sha))
(folder/"manifest.json").write_text(json.dumps(manifest,indent=2))
print(json.dumps({"packages":len(manifest),"verified_sha256":True}))
