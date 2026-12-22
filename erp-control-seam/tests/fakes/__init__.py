"""Fake ERP servers for the connector contract tests: no network, no credentials.

Each fake answers the HTTP its connector sends, as far as the documentation read describes it,
and lets a test play an accountant working in the ERP. `http.FaultyTransport` plays the network.
"""
