import os

import uvicorn

from .server import create_mcp_app

if __name__ == "__main__":
    uvicorn.run(create_mcp_app(), host="0.0.0.0", port=int(os.getenv("PORT", "8001")), log_level="info")
