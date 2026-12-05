# Review Sentiment Portal (Azure App Service + AI Language + Cosmos DB + Redis)

Browser -> Flask API on App Service -> (1) Redis cache check -> (2) Azure AI Language sentiment -> (3) save to Cosmos DB -> (4) cache result with TTL.

## 1. Run locally (no Azure needed)
```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                  # MOCK_MODE=true is already set
flask --app app run
```
Open http://127.0.0.1:5000

## 2. Create the Azure resources
Use ONE region for everything. Check Azure Managed Redis is offered there; if not, pick a nearby region.

```bash
RG=rg-sentiment-portal
LOC=westeurope            # change if needed
SUF=$RANDOM
az group create -n $RG -l $LOC

# Azure AI Language (free F0 tier, one per subscription)
az cognitiveservices account create -n lang$SUF -g $RG -l $LOC --kind TextAnalytics --sku F0 --yes
az cognitiveservices account show -n lang$SUF -g $RG --query properties.endpoint -o tsv
az cognitiveservices account keys list -n lang$SUF -g $RG --query key1 -o tsv

# Cosmos DB for NoSQL (free tier: only one account per subscription can have it)
az cosmosdb create -n cosmos$SUF -g $RG --enable-free-tier true --locations regionName=$LOC
az cosmosdb show -n cosmos$SUF -g $RG --query documentEndpoint -o tsv
az cosmosdb keys list -n cosmos$SUF -g $RG --query primaryMasterKey -o tsv
```
The app creates the database and container itself on first request.

**Redis: create in the portal -> "Azure Managed Redis"**
- Do NOT use "Azure Cache for Redis". Microsoft is retiring it and new Basic/Standard/Premium caches can't be created any more.
- Smallest size (B0) is fine. Authentication: Access Keys. Clustering policy: **Enterprise** (works with the plain `redis` Python client; the OSS policy needs a cluster-aware client).
- Copy: host name, port (10000), and primary access key.
- It has no free tier that I could confirm: create it last, take your screenshots, then delete everything.

## 3. Deploy to App Service
```bash
APP=sentiment-portal-$SUF
az webapp up -n $APP -g $RG -l $LOC --runtime "PYTHON:3.12" --sku B1

az webapp config appsettings set -n $APP -g $RG --settings \
  LANGUAGE_ENDPOINT="https://..." LANGUAGE_KEY="..." \
  COSMOS_ENDPOINT="https://..." COSMOS_KEY="..." \
  REDIS_HOST="....redis.azure.net" REDIS_PORT=10000 REDIS_KEY="..." \
  CACHE_TTL_SECONDS=3600

az webapp config set -n $APP -g $RG --startup-file "gunicorn --bind=0.0.0.0 --timeout 120 app:app"
```
Open https://$APP.azurewebsites.net. Submit the same review twice: the second answer should say "served from Redis cache" and be much faster.

## 4. Clean up (avoid charges)
```bash
az group delete -n $RG --yes --no-wait
```

## 5. Upgrades that look great on a CV
- Move keys to **Azure Key Vault** with App Service **managed identity** (your Entra ID skills).
- Add **Application Insights** and show cache hit rate.
- Put the code on GitHub and deploy with **GitHub Actions**.
- Add a small architecture diagram and screenshots to the repo README.

## Talking points for interviews
- **Cache-aside pattern:** check cache -> on miss call the service -> store with TTL. Cache failures never break the app (try/except).
- **Why cache:** identical reviews skip a paid API call and answer faster.
- **Cosmos DB:** NoSQL document store; partition key `/id` spreads writes evenly; discuss RU/s cost of cross-partition queries.
- **Secrets:** app settings today, Key Vault + managed identity as the next step.
