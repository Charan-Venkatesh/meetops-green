"""Build the Amplify static site: backend/static/index.html + a shim that sends API calls to the API Gateway URL.

Run before `aws amplifygen3 deploy --prebuilt public` (CI does this on every push to main).
"""
import os
import pathlib

root = pathlib.Path(__file__).resolve().parent.parent
api = os.getenv("MEETOPS_API", "https://j1dois3q5m.execute-api.ap-southeast-2.amazonaws.com")
src = (root / "backend/static/index.html").read_text(encoding="utf-8")
shim = ('<script>window.MEETOPS_API="%s";(function(){var f=window.fetch;window.fetch=function(u,o){'
        "return f(typeof u==='string'&&u.charAt(0)==='/'?window.MEETOPS_API+u:u,o)}})()</script>" % api)
out = src.replace("<head>", "<head>" + shim, 1).replace("location.origin+'/mcp'", "(window.MEETOPS_API||location.origin)+'/mcp'")
(root / "deploy/amplify-site/public/index.html").write_text(out, encoding="utf-8")
print("built deploy/amplify-site/public/index.html ->", api)
