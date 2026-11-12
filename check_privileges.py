import os, json
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()
client = MongoClient(os.environ["MONGO_URI"])
info = client["elabs-prod"].command("connectionStatus", showPrivileges=True)["authInfo"]

print("Roles:", info["authenticatedUserRoles"])
print("\nPrivileges:")
for p in info["authenticatedUserPrivileges"]:
    res = p["resource"]
    print(f"  db={res.get('db')!r} collection={res.get('collection')!r} actions={p['actions']}")