"""Exchange the authorization code for a token and save token.json"""
import json
import requests

CLIENT_ID = "141099470511-j9dqromvvre20onhnq1l8ca5lpeictdq.apps.googleusercontent.com"
TOKEN_FILE = "/home/ubuntu/bots/assistant_bot/token.json"

# Read client secret from credentials.json
with open("/home/ubuntu/bots/assistant_bot/credentials.json") as f:
    creds_data = json.load(f)

installed = creds_data.get("installed", {})
client_secret = installed.get("client_secret", "")
client_id = installed.get("client_id", CLIENT_ID)

AUTH_CODE = "4/1Aci98E98SrBo7cTr6AbBLxi_CzqEdPK9FVFjiZZS7hX7jurWMMKB-ptizuw"

response = requests.post(
    "https://oauth2.googleapis.com/token",
    data={
        "code": AUTH_CODE,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
        "grant_type": "authorization_code",
    },
)

data = response.json()
print("Response:", json.dumps(data, indent=2))

if "access_token" in data:
    # Build token.json compatible with google-auth library
    token_data = {
        "token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": ["https://www.googleapis.com/auth/calendar"],
        "expiry": None,
    }
    with open(TOKEN_FILE, "w") as f:
        json.dump(token_data, f, indent=2)
    print(f"\n✅ token.json saved to {TOKEN_FILE}")
else:
    print("\n❌ Failed to get token. Error:", data.get("error"), data.get("error_description"))
