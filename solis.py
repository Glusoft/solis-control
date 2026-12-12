"""SolisCloud API helper: signed POST requests.

Usage: python3 solis.py <env_path> <api_path> '<json body>'
"""
import base64, hashlib, hmac, json, sys, urllib.request
from email.utils import formatdate


def load_env(path):
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def call(env, path, body):
    data = json.dumps(body).encode()
    md5 = base64.b64encode(hashlib.md5(data).digest()).decode()
    ctype = "application/json"
    date = formatdate(usegmt=True)
    to_sign = f"POST\n{md5}\n{ctype}\n{date}\n{path}"
    sig = base64.b64encode(
        hmac.new(env["SOLISSECRET"].encode(), to_sign.encode(), hashlib.sha1).digest()
    ).decode()
    req = urllib.request.Request(
        env["SOLISAPIURL"].rstrip("/") + path,
        data=data,
        method="POST",
        headers={
            "Content-MD5": md5,
            "Content-Type": ctype,
            "Date": date,
            "Authorization": f"API {env['SOLISKEYID']}:{sig}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:500]}


if __name__ == "__main__":
    env = load_env(sys.argv[1])
    print(json.dumps(call(env, sys.argv[2], json.loads(sys.argv[3])), indent=1))
