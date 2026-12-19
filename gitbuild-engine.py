import requests
import json

username = "S1D-4BD"
url = f"https://api.github.com/users/{username}"

response = requests.get(url)
response.raise_for_status()
data = response.json()

repo_url = data["repos_url"]

repo_response = requests.get(repo_url, params={"per_page": 100})
repo_response.raise_for_status()
repo_data = repo_response.json()

for repo in repo_data:
    repo_name = repo["name"]

    url2 = f"https://api.github.com/repos/{username}/{repo_name}/languages"

    lang_response = requests.get(url2)
    lang_response.raise_for_status()
    lang_data = lang_response.json()

    repo["languages"] = lang_data

    print(f"repo: {repo_name}, languages: {lang_data}")

# with open("repo_data.json", "w") as f:
#     json.dump(repo_data, f, indent=4)