"""Inventory and stable port reservations for personal identities."""
from avatar.contracts.db import StatementSpec


_PORT_COUNTS = StatementSpec('profile.entity_port_inventory', """SELECT
    (SELECT count(*) FROM avatar_entity_ports) AS allocated,
    (SELECT count(*) FROM avatars WHERE identity_status='active' AND aic NOT LIKE 'DEMO-%%') AS registered""")
_AVAILABLE_PORT = StatementSpec('profile.entity_port_available',
                                'SELECT avatar_available_entity_port(%s,%s) AS port')
_PORTS = StatementSpec('profile.entity_ports', 'SELECT user_id,port FROM avatar_entity_ports WHERE user_id=ANY(%s::text[])')
_RESERVE_PORT = StatementSpec('profile.entity_port_reserve', 'INSERT INTO avatar_entity_ports(user_id,port) VALUES(%s,%s)')


def entity_port_counts(db):
    return db.query_one(_PORT_COUNTS)


def available_port(db, start, end):
    return db.query_one(_AVAILABLE_PORT, (start, end))['port']


def entity_ports(db, owners):
    return {row['user_id']: row['port'] for row in db.query_all(_PORTS, (list(owners),))}


def reserve_entity_port(db, user_id, port):
    db.execute(_RESERVE_PORT, (user_id, port))
