"""Octopus (Kraken) GraphQL helper. Only ever reads."""
import json, sys, urllib.request

URL = "https://api.oegb-kraken.energy/v1/graphql/"


def gql(query, variables=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    req = urllib.request.Request(
        URL, data=json.dumps({"query": query, "variables": variables or {}}).encode(), headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, "body": e.read().decode()[:500]}


def get_token(env):
    r = gql(
        "mutation($k:String!){obtainKrakenToken(input:{APIKey:$k}){token}}",
        {"k": env["OCTOPUSAPIKEY"]},
    )
    try:
        return r["data"]["obtainKrakenToken"]["token"]
    except Exception:
        sys.exit("token error: " + json.dumps(r)[:400])


MEASUREMENTS = """query($a:String!,$s:DateTime!,$e:DateTime!,$m:String!,$after:String){account(accountNumber:$a){properties{
 measurements(first:99,after:$after,startAt:$s,endAt:$e,timezone:"Europe/London",utilityFilters:[{electricityFilters:{
   readingFrequencyType:THIRTY_MIN_INTERVAL,marketSupplyPointId:$m,readingDirection:CONSUMPTION}}]){
  pageInfo{hasNextPage endCursor}
  edges{node{value ... on IntervalMeasurementType{startAt endAt}
   metaData{statistics{type label value costInclTax{estimatedAmount}}}}}}}}}"""


def half_hourly(env, token, start_iso, end_iso):
    """Half-hourly electricity import with Octopus's estimated cost breakdown (pence)."""
    rows, after = [], None
    for _ in range(40):
        r = gql(MEASUREMENTS, {"a": env["OCTOPUSACCOUNT"], "s": start_iso, "e": end_iso,
                               "m": env["OCTOPUSELECMPAN"], "after": after}, token)
        if "errors" in r or "http_error" in r:
            raise RuntimeError(json.dumps(r)[:400])
        page = None
        for p in r["data"]["account"]["properties"]:
            if p["measurements"]["edges"]:
                page = p["measurements"]
                rows += [e["node"] for e in page["edges"]]
        if not page or not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return rows
