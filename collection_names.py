import os
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv()
client= MongoClient(os.environ["MONGO_URI"])
db= client[os.environ["MONGO_DB"]]

for name in db.list_collection_names():
    if "itclabs_prod" in name:
        print(name)