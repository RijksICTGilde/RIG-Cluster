# The standard image already ships pgvector, so nothing needs compiling here. The plain
# "17" tag is CNPG's legacy image on Debian bullseye, whose security packages are gone
# from the Debian mirror; building pgvector on it fails at apt-get install.
# De build-datumstempel in de tag is het derde cijfer dat CNPG niet publiceert; hij wijst
# altijd naar dezelfde build, en de packageRule voor dit image in renovate.json houdt hem bij.
FROM ghcr.io/cloudnative-pg/postgresql:17.12-202611300810-standard-bookworm@sha256:c9b09756f0d36b1a38a4dc7b88ad2cd2b368790461dcace4000f6770ec2b07bb

USER root

# Copy full-text search dictionary files for Dutch and English
COPY tsearch_data/ /usr/share/postgresql/17/tsearch_data/

USER 26
