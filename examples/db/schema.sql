-- Minimal maintenance system-of-record schema used by the MaintenanceData tool.
-- Synthetic data only. Registrations, defects and MEL text below are invented for the demo.

CREATE TABLE aircraft (
  aircraft_id        BIGSERIAL PRIMARY KEY,
  tenant_id          TEXT NOT NULL,
  registration       TEXT NOT NULL,
  fleet_type         TEXT NOT NULL,          -- ICAO designator: A20N, B38M, AT76
  msn                TEXT NOT NULL,
  status             TEXT NOT NULL CHECK (status IN ('SERVICEABLE','AOG','IN_CHECK')),
  current_station    TEXT,
  last_flight_at     TIMESTAMPTZ,
  total_flight_hours NUMERIC(10,1),
  total_cycles       INTEGER,
  UNIQUE (tenant_id, registration)
);

CREATE TABLE defect (
  defect_id     TEXT PRIMARY KEY,
  aircraft_id   BIGINT NOT NULL REFERENCES aircraft(aircraft_id),
  ata_chapter   TEXT NOT NULL,
  description   TEXT NOT NULL,
  mel_item      TEXT,
  mel_category  CHAR(1) CHECK (mel_category IN ('A','B','C','D')),
  status        TEXT NOT NULL CHECK (status IN ('OPEN','CLOSED')),
  raised_at     TIMESTAMPTZ NOT NULL,
  due_at        TIMESTAMPTZ,
  station       TEXT
);
CREATE INDEX defect_open_idx ON defect (aircraft_id) WHERE status = 'OPEN';

CREATE TABLE mel_item (
  tenant_id       TEXT NOT NULL,
  fleet_type      TEXT NOT NULL,
  item            TEXT NOT NULL,
  title           TEXT NOT NULL,
  repair_category CHAR(1) NOT NULL,
  installed       INTEGER NOT NULL,
  required        INTEGER NOT NULL,
  remarks         TEXT NOT NULL,
  revision        TEXT NOT NULL,
  PRIMARY KEY (tenant_id, fleet_type, item)
);

CREATE TABLE component (
  component_id  BIGSERIAL PRIMARY KEY,
  tenant_id     TEXT NOT NULL,
  part_number   TEXT NOT NULL,
  serial_number TEXT NOT NULL,
  UNIQUE (tenant_id, part_number, serial_number)
);

CREATE TABLE component_event (
  component_id BIGINT NOT NULL REFERENCES component(component_id),
  event_type   TEXT NOT NULL CHECK (event_type IN ('INSTALL','REMOVE','SHOP_VISIT')),
  event_at     TIMESTAMPTZ NOT NULL,
  aircraft_reg TEXT,
  position     TEXT,
  reason       TEXT
);

-- Read-only role used by the Lambda. No INSERT/UPDATE/DELETE anywhere.
CREATE ROLE copilot_reader LOGIN;
GRANT SELECT ON aircraft, defect, mel_item, component, component_event TO copilot_reader;
ALTER ROLE copilot_reader SET default_transaction_read_only = on;
ALTER ROLE copilot_reader SET statement_timeout = '5s';

-- Synthetic seed data
INSERT INTO aircraft (tenant_id, registration, fleet_type, msn, status, current_station, last_flight_at, total_flight_hours, total_cycles)
VALUES ('example-air','VT-EXA','A20N','10421','SERVICEABLE','BLR', now() - interval '3 hours', 18233.4, 9120),
       ('example-air','VT-EXB','A20N','10488','AOG','BOM', now() - interval '20 hours', 15502.0, 8034);

INSERT INTO defect VALUES
 ('D-88213', 1, '21', 'Pack 1 inoperative, fault message on ECAM', '21-51-01', 'C', 'OPEN', now() - interval '2 days', now() + interval '8 days', 'BLR'),
 ('D-88240', 2, '32', 'Brake 3 wear pin flush with housing',        NULL,       NULL, 'OPEN', now() - interval '20 hours', now(), 'BOM');

INSERT INTO mel_item VALUES
 ('example-air','A20N','21-51-01','Air Conditioning Pack','C',2,1,
  'One may be inoperative provided flight is conducted at or below FL310 and the (O) procedure is applied. (Synthetic text.)','47');
