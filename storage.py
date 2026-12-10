"""One temporary HTTPS object for an Instagram fetch, using S3 SigV4."""
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import re
from urllib.parse import quote, urlsplit

KEYS=("CLIPDISPATCH_S3_ENDPOINT","CLIPDISPATCH_S3_BUCKET","CLIPDISPATCH_S3_REGION","CLIPDISPATCH_S3_ACCESS_KEY","CLIPDISPATCH_S3_SECRET_KEY")


def staging_configured(env):
    return all(env.get(k) for k in KEYS)


def _sign(key,message):
    return hmac.new(key,message.encode(),"sha256").digest()


def signed_url(env,key,method,when=None,expires=3600):
    if not staging_configured(env):
        raise ValueError("S3 staging not configured")
    endpoint,bucket,region,access,secret=[env[k] for k in KEYS]
    parsed=urlsplit(endpoint)
    if (parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("","/")):
        raise ValueError("Use an HTTPS S3 endpoint without a path")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]",bucket) or not re.fullmatch(r"[a-z0-9-]{2,32}",region):
        raise ValueError("Invalid bucket or region")
    if not re.fullmatch(r"stage/[a-f0-9]{32}\.mp4",key) or method not in ("PUT","GET") or not 1<=expires<=21600:
        raise ValueError("Invalid staging parameters")
    when=(when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    date=when.strftime("%Y%m%d");stamp=when.strftime("%Y%m%dT%H%M%SZ")
    scope=f"{date}/{region}/s3/aws4_request"
    path=f"/{bucket}/{key}"
    params={
        "X-Amz-Algorithm":"AWS4-HMAC-SHA256",
        "X-Amz-Credential":access+"/"+scope,"X-Amz-Date":stamp,
        "X-Amz-Expires":str(expires),"X-Amz-SignedHeaders":"host",
    }
    if env.get("CLIPDISPATCH_S3_SESSION_TOKEN"):
        params["X-Amz-Security-Token"]=env["CLIPDISPATCH_S3_SESSION_TOKEN"]
    query="&".join(f"{quote(k,safe='')}={quote(v,safe='')}" for k,v in sorted(params.items()))
    request=f"{method}\n{path}\n{query}\nhost:{parsed.netloc.lower()}\n\nhost\nUNSIGNED-PAYLOAD"
    string=f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
    signing=_sign(_sign(_sign(_sign(("AWS4"+secret).encode(),date),region),"s3"),"aws4_request")
    return f"https://{parsed.netloc.lower()}{path}?{query}&X-Amz-Signature={_sign(signing,string).hex()}"


def stage_mp4(env, job_id, video, connect=http.client.HTTPSConnection):
    key=f"stage/{job_id}.mp4"
    url=urlsplit(signed_url(env,key,"PUT",expires=900))
    conn=connect(url.hostname,port=url.port,timeout=60)
    try:
        with video.open("rb") as f:
            conn.request("PUT",url.path+"?"+url.query,body=f,headers={
                "Content-Type":"video/mp4","Content-Length":str(video.stat().st_size)
            })
            resp=conn.getresponse()
            if resp.status not in (200,201,204):
                raise OSError("Staging upload wasn't accepted")
            resp.read(1024)
    finally:
        conn.close()
    return signed_url(env,key,"GET",expires=6*3600)
