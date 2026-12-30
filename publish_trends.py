"""Publish only allowlisted public trend values, never the Actions checkpoint."""
import base64
import json
import os
from pathlib import Path
import re
import requests

BRANCH = "trend-status"


def snapshot(cache):
    data = {}
    for key,item in cache.get("trend",{}).items():
        if not re.fullmatch(r"(us|crypto|kr):[A-Z0-9.\-]{1,26}",key):
            continue
        x = item.get("signal")
        if not x or x.get("score") is None:
            continue
        data[key] = {"model":str(x.get("model") or "")[:24], "score":int(x["score"]), "delta":int(x["delta"]),
                     "time":int(x["asof"]), "groups":[None if g is None else int(g) for g in x["groups"]],
                     "partial":bool(item.get("missing")) or len(x["parts"])<sum(w>0 for w in x["signature"][1]),
                     "weights":[int(w) for w in x["signature"][1]]}
    return data


def main():
    cache = Path(".intraday_state/state.json")
    if not cache.exists():
        return
    data = snapshot(json.loads(cache.read_text()))
    api = "https://api.github.com/repos/"+os.environ["GITHUB_REPOSITORY"]
    session = requests.Session()
    session.headers["Authorization"] = "Bearer "+os.environ["GH_TOKEN"]
    url = api+"/contents/scores.json"
    r = session.get(url,params={"ref":BRANCH},timeout=15)
    body = dict(branch=BRANCH,message="Refresh trend summary [skip ci]")
    if r.ok:
        obj = r.json()
        body["sha"] = obj["sha"]
        prior = json.loads(base64.b64decode(obj["content"]))
        # Limit updates in the data branch to half-hour intervals unless coverage changes.
        if data==prior or (data.keys()==prior.keys() and all(
                x["model"]==prior[k].get("model") and x["time"]//1800==prior[k]["time"]//1800 and
                x["partial"]==prior[k]["partial"] and x["weights"]==prior[k]["weights"]
                for k,x in data.items())):
            return
    elif r.status_code==404:
        if not data:
            return
        branch = session.get(api+"/git/ref/heads/"+BRANCH,timeout=15)
        if branch.status_code==404:
            session.post(api+"/git/refs",json={"ref":"refs/heads/"+BRANCH,
                         "sha":os.environ["GITHUB_SHA"]},timeout=15).raise_for_status()
        else:
            branch.raise_for_status()
    else:
        r.raise_for_status()
    body["content"] = base64.b64encode(json.dumps(data,sort_keys=True).encode()).decode()
    session.put(url,json=body,timeout=15).raise_for_status()
    print(f"추세 요약 갱신 · {len(data)}종목")


if __name__=="__main__":
    main()
