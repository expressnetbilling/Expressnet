"""Central RADIUS and RadSec boundary.

``server`` handles authentication and accounting packets, ``provisioning``
prepares customer/NAS records, and ``coa`` handles disconnect requests.
Router configuration belongs in ``network.services.provisioning`` instead.
"""
