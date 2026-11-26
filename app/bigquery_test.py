import os
from google.cloud import bigquery

project_id = os.environ['GOOGLE_CLOUD_PROJECT']
client = bigquery.Client(project=project_id, location='EU')
query = f'SELECT id, name, city FROM `{project_id}.wif_lab.customers` ORDER BY id'
config = bigquery.QueryJobConfig(maximum_bytes_billed=100_000_000)
print('Executing BigQuery query...')
for row in client.query(query, job_config=config).result():
    print(dict(row))
print('Query completed successfully')
