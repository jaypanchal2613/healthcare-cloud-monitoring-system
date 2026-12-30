import os
import psycopg2
import sqlite3
from contextlib import closing
from health_checker import get_db_connection, sync_pending_results, pending_count


SLA_TARGET = 99.5


def get_connection():
    return get_db_connection()


def calculate_sla():
    try:
        # Flush older observations before calculating the SLA.
        sync_pending_results()

        if pending_count():
            print("SLA report unavailable: monitoring records are pending.")
            return 1

        with closing(get_connection()) as connection, connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        service_name,
                        COUNT(*) AS total_checks,
                        COUNT(*) FILTER (WHERE status = 'UP') AS successful_checks
                    FROM monitoring_logs
                    WHERE checked_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'
                    GROUP BY service_name
                    ORDER BY service_name
                """)
                results = cursor.fetchall()

        if pending_count():
            print("SLA report unavailable: monitoring records are pending.")
            return 1

    except (psycopg2.Error, sqlite3.Error, OSError) as error:
        print("SLA report unavailable; monitoring data could not be synchronized or read:", error)
        return 1

    print("\nHEALTHCARE CLOUD SLA REPORT")
    print("============================")
    print("Monitoring Period: Last 24 Hours")
    print("SLA Target:", SLA_TARGET, "%")

    if not results:
        print("\nNo monitoring records found in the last 24 hours.")

    for service, total, successful in results:

        availability = (successful / total) * 100

        compliance = (
            "COMPLIANT"
            if availability >= SLA_TARGET
            else "VIOLATION"
        )

        print("\nService:", service)
        print("Total Checks:", total)
        print("Successful Checks:", successful)
        print("Failed Checks:", total - successful)
        print("Availability:", round(availability, 2), "%")
        print("SLA Status:", compliance)

    return 0


if __name__ == "__main__":
    raise SystemExit(calculate_sla())
