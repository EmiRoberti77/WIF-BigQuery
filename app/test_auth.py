import google.auth
from google.auth.transport.requests import Request

credentials, project = google.auth.default(
    scopes=['https://www.googleapis.com/auth/cloud-platform']
)
credentials.refresh(Request())
print('Authentication successful')
print('Credential type:', type(credentials).__name__)
print('Token expiry:', credentials.expiry)
print('Valid credentials:', credentials.valid)
