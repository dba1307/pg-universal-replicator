# OPTIONAL helpers: not called by main.py. Install the SDKs with `pip install -r requirements-cloud.txt`.
# UNTESTED against live cloud accounts; review each call before relying on it.


def restore_aws_rds_snapshot(
    snapshot_id: str, target_instance_id: str, instance_class: str, subnet_group: str
):
    """Restores a multi-TB AWS RDS snapshot to a new target instance."""
    import boto3

    rds = boto3.client("rds")
    print(f"[INFO] Restoring AWS RDS snapshot '{snapshot_id}' to '{target_instance_id}'...")
    rds.restore_db_instance_from_db_snapshot(
        DBInstanceIdentifier=target_instance_id,
        DBSnapshotIdentifier=snapshot_id,
        DBInstanceClass=instance_class,
        DBSubnetGroupName=subnet_group,
        PubliclyAccessible=False,
    )
    waiter = rds.get_waiter("db_instance_available")
    waiter.wait(DBInstanceIdentifier=target_instance_id)
    print(f"[OK] AWS RDS instance '{target_instance_id}' is available.")


def restore_gcp_cloudsql_backup(project_id: str, source_instance: str, target_instance: str, backup_id: int):
    """Restores a GCP Cloud SQL backup run to a target instance."""
    from google.cloud import sql_v1

    instances_client = sql_v1.SqlInstancesServiceClient()
    print(f"[INFO] Restoring GCP Cloud SQL backup {backup_id} to '{target_instance}'...")
    request = sql_v1.SqlInstancesRestoreBackupRequest(
        project=project_id,
        instance=target_instance,
        body=sql_v1.InstancesRestoreBackupRequest(
            restore_backup_context=sql_v1.RestoreBackupContext(
                backup_run_id=backup_id,
                instance_id=source_instance,
            )
        ),
    )
    operation = instances_client.restore_backup(request=request)
    operation.result()
    print(f"[OK] GCP Cloud SQL instance '{target_instance}' restored.")


def restore_azure_postgres_pitr(
    subscription_id: str, resource_group: str, source_server_id: str, target_server_name: str, location: str, restore_time_iso: str
):
    """Restores an Azure PostgreSQL Flexible Server via Point-in-Time Restore."""
    from azure.identity import DefaultAzureCredential
    from azure.mgmt.rdbms.postgresql_flexibleservers import PostgreSQLManagementClient

    credential = DefaultAzureCredential()
    client = PostgreSQLManagementClient(credential, subscription_id)
    print(f"[INFO] Restoring Azure PostgreSQL '{target_server_name}' to {restore_time_iso}...")
    poller = client.servers.begin_create(
        resource_group_name=resource_group,
        server_name=target_server_name,
        parameters={
            "location": location,
            "create_mode": "PointInTimeRestore",
            "source_server_resource_id": source_server_id,
            "point_in_time_utc": restore_time_iso,
        },
    )
    poller.result()
    print(f"[OK] Azure PostgreSQL instance '{target_server_name}' restored.")
