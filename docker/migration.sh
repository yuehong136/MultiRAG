#!/bin/bash

# MultiRAG Data Migration Script
# Usage: ./migration.sh [-p project_name] [backup|restore|export-stores|prepare-stores] [backup_folder]
#
# This script helps you backup and restore MultiRAG Docker volumes
# including PostgreSQL, MinIO, Valkey, and Milvus data.

set -eo pipefail
umask 077

# Default values
DEFAULT_BACKUP_FOLDER="backup"
DEFAULT_PROJECT_NAME="docker"
VOLUME_BASES=("postgres19_data" "minio_data" "valkey9_data" "milvus_etcd_data" "milvus_minio_data" "milvus_data")
BACKUP_FILES=("postgres19_backup.tar.gz" "minio_backup.tar.gz" "valkey9_backup.tar.gz" "milvus_etcd_backup.tar.gz" "milvus_minio_backup.tar.gz" "milvus_backup.tar.gz")

# Build volume names from project name and base names
build_volume_names() {
    VOLUMES=()
    for base in "${VOLUME_BASES[@]}"; do
        VOLUMES+=("${PROJECT_NAME}_${base}")
    done
}

# Function to display help information
show_help() {
    echo "MultiRAG Data Migration Tool"
    echo ""
    echo "USAGE:"
    echo "  $0 [-p project_name] <operation> [backup_folder]"
    echo ""
    echo "OPERATIONS:"
    echo "  export-stores DIR [--postgres-dump FILE] - Export one database and a Valkey RDB with writers stopped"
    echo "  prepare-stores DIR - Verify and restore into fresh PostgreSQL 19 and Valkey 9 volumes"
    echo "  backup   - Archive stopped volumes for same-version recovery"
    echo "  restore  - Restore MultiRAG data volumes from backup"
    echo "  help     - Show this help message"
    echo ""
    echo "OPTIONS:"
    echo "  -p project_name  - Docker Compose project name (default: '$DEFAULT_PROJECT_NAME')"
    echo "                     Use this when you started MultiRAG with 'docker compose -p <name>'"
    echo ""
    echo "PARAMETERS:"
    echo "  backup_folder    - Name of backup folder (default: '$DEFAULT_BACKUP_FOLDER')"
    echo ""
    echo "EXAMPLES:"
    echo "  $0 backup                          # Backup with default project name 'docker'"
    echo "  $0 backup my_backup                # Backup to './my_backup' folder"
    echo "  $0 restore                         # Restore from './backup' folder"
    echo "  $0 restore my_backup               # Restore from './my_backup' folder"
    echo "  $0 -p multirag backup              # Backup volumes for project 'multirag'"
    echo "  $0 -p multirag restore my_backup   # Restore volumes for project 'multirag'"
    echo ""
    echo "DOCKER VOLUMES (with default project name '$DEFAULT_PROJECT_NAME'):"
    echo "  - ${DEFAULT_PROJECT_NAME}_postgres19_data       (PostgreSQL database)"
    echo "  - ${DEFAULT_PROJECT_NAME}_minio_data          (MinIO object storage)"
    echo "  - ${DEFAULT_PROJECT_NAME}_valkey9_data          (Valkey cache)"
    echo "  - ${DEFAULT_PROJECT_NAME}_milvus_etcd_data    (Milvus etcd metadata)"
    echo "  - ${DEFAULT_PROJECT_NAME}_milvus_minio_data   (Milvus MinIO storage)"
    echo "  - ${DEFAULT_PROJECT_NAME}_milvus_data         (Milvus vector data)"
    echo ""
    echo "NOTE:"
    echo "  If you started MultiRAG with 'docker compose -p myproject up', the volume"
    echo "  names will be prefixed with 'myproject' instead of 'docker'. In that case,"
    echo "  use '-p myproject' with this script to match the correct volumes."
}

# Function to check if Docker is running
check_docker() {
    if ! docker info >/dev/null 2>&1; then
        echo "❌ Error: Docker is not running or not accessible"
        echo "Please start Docker and try again"
        exit 1
    fi
}

# Function to check if volume exists
volume_exists() {
    local volume_name=$1
    docker volume inspect "$volume_name" >/dev/null 2>&1
}

# Stop if a running container has an exact target mount, even in another project.
check_containers_using_volumes() {
    local volume containers
    for volume in "${VOLUMES[@]}"; do
        containers=$(docker ps --filter "volume=$volume" --format '{{.Names}}')
        if [ -n "$containers" ]; then
            echo "Stop writers and containers using $volume before backup or restore: $containers" >&2
            exit 1
        fi
    done
}

# Function to perform backup
perform_backup() {
    local backup_folder=$1

    echo "🚀 Starting MultiRAG data backup..."
    echo "📁 Backup folder: $backup_folder"
    echo "🏷️  Project name: $PROJECT_NAME"
    echo ""

    # Check if any containers are using the volumes
    check_containers_using_volumes

    for volume in "${VOLUMES[@]}"; do
        if ! volume_exists "$volume"; then
            echo "Missing volume $volume. For a two-service migration use export-stores." >&2
            exit 1
        fi
    done
    mkdir -p "$backup_folder"
    backup_folder=$(cd "$backup_folder" && pwd)
    if [ -n "$(ls -A "$backup_folder")" ]; then
        echo "Use a new, empty backup directory." >&2
        exit 1
    fi

    local total=${#VOLUMES[@]}

    # Backup each volume
    for i in "${!VOLUMES[@]}"; do
        local volume="${VOLUMES[$i]}"
        local backup_file="${BACKUP_FILES[$i]}"
        local step=$((i + 1))

        echo "📦 Step $step/$total: Backing up $volume..."

        docker run --rm --network none \
            -v "$volume":/source:ro \
            -v "$backup_folder":/backup \
            alpine tar czf "/backup/$backup_file" -C /source .
        echo "✅ Successfully backed up $volume to $backup_folder/$backup_file"
        echo ""
    done

    echo "🎉 Backup completed successfully!"
    echo "📍 Backup location: $backup_folder"

    # List backup files with sizes
    echo ""
    echo "📋 Backup files created:"
    for backup_file in "${BACKUP_FILES[@]}"; do
        if [ -f "$backup_folder/$backup_file" ]; then
            local size=$(ls -lh "$backup_folder/$backup_file" | awk '{print $5}')
            echo "  - $backup_file ($size)"
        fi
    done
}

# Function to perform restore
perform_restore() {
    local backup_folder=$1

    echo "🔄 Starting MultiRAG data restore..."
    echo "📁 Backup folder: $backup_folder"
    echo "🏷️  Project name: $PROJECT_NAME"
    echo ""

    # Check if any containers are using the volumes
    check_containers_using_volumes

    # Check if backup folder exists
    if [ ! -d "$backup_folder" ]; then
        echo "❌ Error: Backup folder '$backup_folder' does not exist"
        exit 1
    fi

    backup_folder=$(cd "$backup_folder" && pwd)

    # Check if all backup files exist
    local missing_files=()
    for backup_file in "${BACKUP_FILES[@]}"; do
        if [ ! -f "$backup_folder/$backup_file" ]; then
            missing_files+=("$backup_file")
        fi
    done

    if [ ${#missing_files[@]} -gt 0 ]; then
        echo "❌ Error: Missing backup files:"
        for file in "${missing_files[@]}"; do
            echo "  - $file"
        done
        echo "Please ensure all backup files are present in '$backup_folder'"
        exit 1
    fi

    # Never mix a stopped server's existing files with an archive.
    for volume in "${VOLUMES[@]}"; do
        if volume_exists "$volume"; then
            echo "Use a fresh restore project. Target volume exists: $volume" >&2
            exit 1
        fi
    done
    for backup_file in "${BACKUP_FILES[@]}"; do
        tar tzf "$backup_folder/$backup_file" >/dev/null
    done

    local total=${#VOLUMES[@]}

    # Create volumes and restore data
    for i in "${!VOLUMES[@]}"; do
        local volume="${VOLUMES[$i]}"
        local backup_file="${BACKUP_FILES[$i]}"
        local step=$((i + 1))

        echo "🔧 Step $step/$total: Restoring $volume..."

        docker volume create --label "com.docker.compose.project=$PROJECT_NAME" \
            --label "com.docker.compose.volume=${VOLUME_BASES[$i]}" "$volume"

        # Restore data
        echo "  📥 Restoring data from $backup_file..."
        docker run --rm --network none \
            -v "$volume":/target \
            -v "$backup_folder":/backup:ro \
            alpine tar xzf "/backup/$backup_file" -C /target

        echo "✅ Successfully restored $volume"
        echo ""
    done

    echo "🎉 Restore completed successfully!"
    echo "💡 You can now start your MultiRAG services"
}

# Main script logic
main() {
    # Parse -p flag
    PROJECT_NAME="$DEFAULT_PROJECT_NAME"
    while [ $# -gt 0 ]; do
        case "$1" in
            -p)
                if [ -z "${2:-}" ]; then
                    echo "❌ Error: -p requires a project name argument"
                    exit 1
                fi
                PROJECT_NAME="$2"
                shift 2
                ;;
            *)
                break
                ;;
        esac
    done

    if [[ ! "$PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
        echo "Invalid Compose project name: $PROJECT_NAME" >&2
        exit 1
    fi

    # Build volume names based on project name
    build_volume_names

    # Parse remaining positional arguments
    local operation=${1:-}
    local backup_folder=${2:-$DEFAULT_BACKUP_FOLDER}

    # Handle help or no arguments
    if [ -z "$operation" ] || [ "$operation" = "help" ] || [ "$operation" = "-h" ] || [ "$operation" = "--help" ]; then
        show_help
        exit 0
    fi

    check_docker
    # Logical migration never unpacks old server data directories into new volumes.
    if [ "$operation" = "export-stores" ] || [ "$operation" = "prepare-stores" ]; then
        exec python3 "$(dirname "$0")/migrate_stores.py" "$PROJECT_NAME" "$@"
    fi

    # Validate operation
    case "$operation" in
        backup)
            perform_backup "$backup_folder"
            ;;
        restore)
            perform_restore "$backup_folder"
            ;;
        *)
            echo "❌ Error: Invalid operation '$operation'"
            echo ""
            show_help
            exit 1
            ;;
    esac
}

# Run main function with all arguments
main "$@"
