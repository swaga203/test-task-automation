CREATE TABLE IF NOT EXISTS videos (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    file_path TEXT NOT NULL,
    video_url TEXT NOT NULL,
    processed_file_path TEXT,
    processed_video_url TEXT,
    zoom_events JSONB,
    zoom_status TEXT NOT NULL DEFAULT 'pending',
    zoom_error TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS companies (
    id SERIAL PRIMARY KEY,
    company_name TEXT NOT NULL UNIQUE,
    language TEXT,
    country TEXT,
    postcode TEXT,
    city TEXT,
    street TEXT,
    house_no TEXT,
    web TEXT,
    status INTEGER,
    impressum_url TEXT,
    legal_name TEXT,
    postal_address TEXT,
    handelsregister TEXT,
    vat_number TEXT,
    phone TEXT,
    email TEXT,
    responsible_person TEXT,
    raw_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
