-- Annual reports filed as Exhibit 13 (Wells Fargo, IBM).
--
-- Some 10-Ks only incorporate their MD&A and risk factors by reference from the annual report
-- to shareholders, which is filed as a separate document of the same filing (exhibit type
-- EX-13). The download step reads each filing's index and downloads those documents next to
-- the primary document (bronze/filings/<cik>/<accession>/<file>); staging fills such items
-- from them (filinglens.parse.references).

-- File names of the filing's EX-13 documents (empty: none), and when the index was read.
ALTER TABLE bronze.filing_manifest
    ADD COLUMN exhibit_docs        text[],
    ADD COLUMN exhibits_checked_at timestamptz;

-- The document a section's text comes from, when it is not the primary document; citations
-- link to it. method 'reference': filled from the reference the item gives.
ALTER TABLE audit.filing_sections ADD COLUMN source_doc text;
ALTER TABLE silver.filing_sections ADD COLUMN source_doc text;

ALTER TABLE silver.filing_sections DROP CONSTRAINT filing_sections_method_check;
ALTER TABLE silver.filing_sections ADD CONSTRAINT filing_sections_method_check
    CHECK (method IN ('heading', 'fallback', 'reference'));
