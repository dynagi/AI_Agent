"""Swiggy Builders Club integration (official MCP servers for Food and Instamart).

Docs: https://mcp.swiggy.com/builders/docs/ (read 2026-11-28). Each user connects their own Swiggy account with
OAuth 2.1 + PKCE (phone + OTP on Swiggy's own page); AURA then calls Swiggy's tools on their behalf.

AURA's rule, enforced in mcp_client.BLOCKED_TOOLS: search, menus, carts, orders and tracking only. Tools that place
an order or take a payment are never called; the user pays in the Swiggy app."""
