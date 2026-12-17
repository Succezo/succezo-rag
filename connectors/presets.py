"""Declarative REST source presets for top-tier business software.

A preset is DATA, not code: the vendor's real public REST endpoint
shape (base URL, path, pagination style, field mapping). The generic
reader in connectors/sync.py interprets it. No vendor SDK is bundled
and no vendor credential is ever stored: the connector config names
an environment variable (auth_env) that holds the caller's own API
token, and the Admin UI / API only ever report whether that variable
is set — never its value.

Pagination types the reader understands:
- after_param: a cursor query/body param whose next value comes from
  a response field (HubSpot style).
- response_cursor: same shape, different param name (Slack style).
- body_cursor: POST body cursor + has_more flag (Notion style).
- next_link: the response carries the next page's URL or path
  (Zendesk / Confluence style).
- startAt: offset paging with a total count (Jira style).
- none: single page.

Field mapping: dot paths into the JSON item; a numeric segment
indexes a list. "title" may be a path, a list of candidate paths
(first non-empty wins), a {"join": [...paths], "sep": " "} object
(first + last name -> full name), or null (falls back to the first
80 chars of the rendered text). "text" paths render as
"last-segment: value" lines; dict/list values render as truncated
JSON, HTML tags are stripped from string values.

Honest limits, per preset (see docs/INTEGRATIONS.md):
- Notion search returns page metadata + properties, not block
  content (block content needs one call per page).
- Salesforce uses SOQL over REST; the token must be a live session
  token — refresh flows are the deployer's job (the env var is
  re-read on every sync, so rotating it needs no config change).
- Confluence Cloud Basic auth: put base64("email:api_token") in the
  env var and set auth_scheme to "Basic".
- Slack needs a bot token with conversations.history scope and a
  channel ID (not a channel name).
"""
from __future__ import annotations
import copy

REST_PRESETS = {
    "hubspot_contacts": {
        "label": "HubSpot — Contacts", "vendor": "HubSpot",
        "base_url": "https://api.hubapi.com", "auth_env_hint": "HUBSPOT_API_KEY",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/crm/v3/objects/contacts",
        "params": {"limit": "100", "properties": "firstname,lastname,email,company,phone"},
        "pagination": {"type": "after_param", "param": "after", "next_path": "paging.next.after"},
        "items_path": "results",
        "fields": {"id": "id", "title": {"join": ["properties.firstname", "properties.lastname"], "sep": " "},
                   "text": ["properties.email", "properties.company", "properties.phone"],
                   "updated": "updatedAt"},
    },
    "hubspot_companies": {
        "label": "HubSpot — Companies", "vendor": "HubSpot",
        "base_url": "https://api.hubapi.com", "auth_env_hint": "HUBSPOT_API_KEY",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/crm/v3/objects/companies",
        "params": {"limit": "100", "properties": "name,domain,industry,phone"},
        "pagination": {"type": "after_param", "param": "after", "next_path": "paging.next.after"},
        "items_path": "results",
        "fields": {"id": "id", "title": "properties.name",
                   "text": ["properties.domain", "properties.industry", "properties.phone"],
                   "updated": "updatedAt"},
    },
    "hubspot_deals": {
        "label": "HubSpot — Deals", "vendor": "HubSpot",
        "base_url": "https://api.hubapi.com", "auth_env_hint": "HUBSPOT_API_KEY",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/crm/v3/objects/deals",
        "params": {"limit": "100", "properties": "dealname,amount,dealstage,closedate"},
        "pagination": {"type": "after_param", "param": "after", "next_path": "paging.next.after"},
        "items_path": "results",
        "fields": {"id": "id", "title": "properties.dealname",
                   "text": ["properties.amount", "properties.dealstage", "properties.closedate"],
                   "updated": "updatedAt"},
    },
    "hubspot_tickets": {
        "label": "HubSpot — Tickets", "vendor": "HubSpot",
        "base_url": "https://api.hubapi.com", "auth_env_hint": "HUBSPOT_API_KEY",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/crm/v3/objects/tickets",
        "params": {"limit": "100", "properties": "subject,content,hs_ticket_priority,hs_ticket_category"},
        "pagination": {"type": "after_param", "param": "after", "next_path": "paging.next.after"},
        "items_path": "results",
        "fields": {"id": "id", "title": "properties.subject",
                   "text": ["properties.content", "properties.hs_ticket_priority", "properties.hs_ticket_category"],
                   "updated": "updatedAt"},
    },
    "salesforce_contacts": {
        "label": "Salesforce — Contacts", "vendor": "Salesforce",
        "base_url": "https://login.salesforce.com", "auth_env_hint": "SALESFORCE_SESSION_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/services/data/v59.0/query",
        "params": {"q": "SELECT Id, Name, Email, Title, Account.Name FROM Contact ORDER BY LastModifiedDate DESC"},
        "pagination": {"type": "next_link", "next_path": "nextRecordsUrl"},
        "items_path": "records",
        "fields": {"id": "Id", "title": "Name",
                   "text": ["Email", "Title", "Account.Name"],
                   "updated": "LastModifiedDate"},
        "notes": "Replace the base URL host with your org's My Domain host; the token must be a live session token.",
    },
    "salesforce_opportunities": {
        "label": "Salesforce — Opportunities", "vendor": "Salesforce",
        "base_url": "https://login.salesforce.com", "auth_env_hint": "SALESFORCE_SESSION_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/services/data/v59.0/query",
        "params": {"q": "SELECT Id, Name, StageName, Amount, CloseDate FROM Opportunity ORDER BY LastModifiedDate DESC"},
        "pagination": {"type": "next_link", "next_path": "nextRecordsUrl"},
        "items_path": "records",
        "fields": {"id": "Id", "title": "Name",
                   "text": ["StageName", "Amount", "CloseDate"],
                   "updated": "LastModifiedDate"},
        "notes": "Replace the base URL host with your org's My Domain host; the token must be a live session token.",
    },
    "zendesk_tickets": {
        "label": "Zendesk — Tickets", "vendor": "Zendesk",
        "base_url": "https://YOURSUBDOMAIN.zendesk.com", "auth_env_hint": "ZENDESK_API_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/api/v2/tickets.json",
        "params": {"page[size]": "100"},
        "pagination": {"type": "next_link", "next_path": "next_page"},
        "items_path": "tickets",
        "fields": {"id": "id", "title": "subject",
                   "text": ["description", "status", "priority"],
                   "updated": "updated_at"},
        "notes": "Replace YOURSUBDOMAIN with your Zendesk subdomain; the token is a Zendesk API token (email/token form uses Basic auth instead).",
    },
    "jira_issues": {
        "label": "Jira — Issues", "vendor": "Atlassian Jira",
        "base_url": "https://YOURSITE.atlassian.net", "auth_env_hint": "JIRA_API_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/rest/api/3/search/jql",
        "params": {"jql": "ORDER BY updated DESC", "fields": "summary,description,status,assignee", "maxResults": "100"},
        "pagination": {"type": "startAt", "param": "startAt", "total_path": "total"},
        "items_path": "issues",
        "fields": {"id": "key", "title": "fields.summary",
                   "text": ["fields.description", "fields.status.name"],
                   "updated": "fields.updated"},
        "notes": "Replace YOURSITE with your Atlassian site; narrow the JQL in the connector config to scope the ingest.",
    },
    "slack_messages": {
        "label": "Slack — Channel history", "vendor": "Slack",
        "base_url": "https://slack.com", "auth_env_hint": "SLACK_BOT_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/api/conversations.history",
        "params": {"channel": "", "limit": "200"},
        "required_params": ["channel"],
        "pagination": {"type": "response_cursor", "param": "cursor", "next_path": "response_metadata.next_cursor"},
        "items_path": "messages",
        "fields": {"id": "ts", "title": None,
                   "text": ["text", "user"],
                   "updated": "ts"},
        "notes": "Channel must be a channel ID (not a name); the bot token needs conversations.history scope and channel membership.",
    },
    "notion_pages": {
        "label": "Notion — Pages (metadata)", "vendor": "Notion",
        "base_url": "https://api.notion.com", "auth_env_hint": "NOTION_API_KEY",
        "auth_scheme": "Bearer", "method": "POST",
        "path": "/v1/search",
        "body": {"page_size": 100},
        "headers": {"Notion-Version": "2022-06-28"},
        "pagination": {"type": "body_cursor", "body_field": "start_cursor", "next_path": "next_cursor", "has_more_path": "has_more"},
        "items_path": "results",
        "fields": {"id": "id",
                   "title": ["properties.Name.title.0.plain_text", "properties.title.title.0.plain_text"],
                   "text": ["properties", "created_time"],
                   "updated": "last_edited_time"},
        "notes": "Search returns page metadata + properties, not block content; filter the search body in the connector config to scope it.",
    },
    "confluence_pages": {
        "label": "Confluence — Pages", "vendor": "Atlassian Confluence",
        "base_url": "https://YOURSITE.atlassian.net", "auth_env_hint": "CONFLUENCE_API_TOKEN",
        "auth_scheme": "Bearer", "method": "GET",
        "path": "/rest/api/content/search",
        "params": {"cql": "", "expand": "body.storage", "limit": "100"},
        "required_params": ["cql"],
        "pagination": {"type": "next_link", "next_path": "_links.next"},
        "items_path": "results",
        "fields": {"id": "id", "title": "title",
                   "text": ["body.storage.value"],
                   "updated": "version.when"},
        "notes": "Replace YOURSITE with your Atlassian site; set a CQL query (e.g. type=page) in the connector config.",
    },
}


def preset_metadata():
    """Public preset catalogue for the Admin UI: endpoint shapes and
    hints only. No secret is ever part of a preset."""
    out = {}
    for key, p in REST_PRESETS.items():
        out[key] = {"label": p["label"], "vendor": p["vendor"], "base_url": p["base_url"],
                    "auth_env_hint": p["auth_env_hint"], "auth_scheme": p["auth_scheme"],
                    "method": p["method"], "path": p["path"],
                    "required_params": list(p.get("required_params") or []),
                    "notes": p.get("notes", "")}
    return out


def resolve_preset(config):
    """Merge a connector config over its preset (config wins). Returns
    the effective reader spec, or the config itself when no preset is
    named (custom REST source)."""
    preset_name = (config or {}).get("preset")
    if not preset_name:
        return copy.deepcopy(config or {})
    preset = REST_PRESETS.get(preset_name)
    if preset is None:
        from common.errors import RagosError
        raise RagosError("validation", f"unknown preset: {preset_name}", 400)
    spec = copy.deepcopy(preset)
    for key in ("base_url", "path", "method", "items_path", "auth_scheme"):
        if config.get(key):
            spec[key] = config[key]
    for key in ("params", "body", "headers", "pagination", "fields"):
        if isinstance(config.get(key), dict):
            merged = dict(spec.get(key) or {})
            merged.update(config[key])
            spec[key] = merged
    for key in ("max_pages", "timeout", "auth_env"):
        if config.get(key) is not None:
            spec[key] = config[key]
    return spec
