import os
import requests
import time
import json
import argparse
import mimetypes
from datetime import datetime

def create_session(auth_email=None, auth_token=None, use_bearer_token=False):
    """
    Create a requests session with proper authentication and headers.
    
    Args:
        auth_email: Email for basic auth (if using email+token)
        auth_token: API token or personal access token
        use_bearer_token: If True, use Bearer token auth instead of Basic Auth
    """
    session = requests.Session()
    session.headers.update({"Accept": "application/json"})
    
    if auth_token:
        if use_bearer_token:
            session.headers.update({"Authorization": f"Bearer {auth_token}"})
        elif auth_email:
            session.auth = (auth_email, auth_token)
        else:
            # If only token provided without email, assume Bearer token
            session.headers.update({"Authorization": f"Bearer {auth_token}"})
    
    return session

def confluence_request(session, method, url, **kwargs):
    """
    Wrapper for Confluence API HTTP requests that handles rate limiting and errors.
    Retries if a 429 Too Many Requests response is received, respecting the Retry-After header.
    """
    while True:
        response = session.request(method, url, timeout=30, **kwargs)
        if response.status_code == 429:
            # Rate limit encountered, wait and retry
            retry_after = int(response.headers.get("Retry-After", "5"))
            print(f"Rate limit hit. Sleeping for {retry_after} seconds...")
            time.sleep(retry_after)
            continue
        # If unauthorized or other client/server error, raise an exception
        if response.status_code >= 400:
            raise Exception(f"Request failed: {method} {url} -> {response.status_code} {response.text}")
        return response

def get_space_id_by_key(session, base_url, space_key):
    """
    Retrieve the internal space ID given a space key. Uses Confluence Cloud REST API v1 (since v2 requires space ID).
    """
    url = f"{base_url}/rest/api/space/{space_key}"
    resp = confluence_request(session, "GET", url)
    data = resp.json()
    return data.get("id")


def get_child_pages(session, base_url, parent_page_id):
    """
    Fetch all direct child pages of the given parent page ID from the source.
    Returns a list of child page metadata (each with id, title, etc.).
    Handles pagination to retrieve all children if not returned in one page.
    """
    children = []
    next_url = f"{base_url}/api/v2/pages/{parent_page_id}/children?limit=100"  # using v2 API to list child pages
    while next_url:
        resp = confluence_request(session, "GET", next_url)
        data = resp.json()
        children.extend(data.get("results", []))
        # If there's a 'next' link in the results, prepare to fetch the next page
        next_link = data.get("_links", {}).get("next")
        if next_link:
            # The 'next' link from API is usually a relative URL; prepend base URL if needed
            if next_link.startswith("/"):
                next_url = base_url + next_link
            else:
                next_url = next_link
        else:
            next_url = None
    # Sort children by the position (order) if available, to preserve original page order under the parent
    children.sort(key=lambda page: page.get("childPosition", 0))
    return children

def get_page_content(session, base_url, page_id):
    """
    Retrieve the full content (storage format) of a page by ID using Confluence REST API v2.
    Returns a dict with page 'id', 'title', and 'body' (storage format content).
    """
    url = f"{base_url}/api/v2/pages/{page_id}?body-format=storage"
    resp = confluence_request(session, "GET", url)
    page_data = resp.json()
    return {
        "id": page_data.get("id"),
        "title": page_data.get("title"),
        # The 'body.storage.value' contains the storage format XHTML content of the page
        "body": page_data.get("body", {}).get("storage", {}).get("value", "")
    }

def get_page_attachments(session, base_url, page_id):
    """
    Fetch all attachments for a given page ID. Returns a list of attachment metadata dicts.
    Also handles pagination in case of many attachments on the page.
    """
    attachments = []
    next_url = f"{base_url}/api/v2/pages/{page_id}/attachments?limit=100"
    while next_url:
        resp = confluence_request(session, "GET", next_url)
        data = resp.json()
        attachments.extend(data.get("results", []))
        # Check for pagination 'next' link
        next_link = data.get("_links", {}).get("next")
        if next_link:
            if next_link.startswith("/"):
                next_url = base_url + next_link
            else:
                next_url = next_link
        else:
            next_url = None
    return attachments

def download_attachment(session, base_url, attachment, page_title, page_id, attach_dir):
    """
    Download a single attachment file from the source Confluence.
    Saves the file into attach_dir under a subfolder named after the page ID.
    Returns the local file path of the downloaded attachment.
    """
    # Determine download URL: combine base URL and attachment's download link
    download_link = attachment.get("downloadLink") or attachment.get("_links", {}).get("download")
    if not download_link:
        return None
    if download_link.startswith("/"):
        download_url = base_url + download_link
    else:
        download_url = download_link
    file_name = attachment.get("title") or attachment.get("fileName") or "attachment.bin"
    # Create a subdirectory for the page to avoid filename collisions between pages
    page_dir = os.path.join(attach_dir, f"page_{page_id}")
    os.makedirs(page_dir, exist_ok=True)
    file_path = os.path.join(page_dir, file_name)
    print(f"Downloading attachment '{file_name}' from page '{page_title}'...")
    resp = confluence_request(session, "GET", download_url, stream=True)
    with open(file_path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=8192):
            if chunk:
                f.write(chunk)
    return file_path

def fetch_page_tree(session, base_url, parent_page_id, attach_dir):
    """
    Recursively fetch the page hierarchy starting from the children of the given parent page.
    Returns a nested dictionary structure containing pages and their children, along with content and attachments.
    """
    tree = []
    # Get immediate children of this parent page
    children = get_child_pages(session, base_url, parent_page_id)
    for child in children:
        page_id = child.get("id")
        title = child.get("title")
        # Fetch the page content (storage format) for the child page
        page_data = get_page_content(session, base_url, page_id)
        # Fetch attachments for the page and download each one
        attachment_meta_list = get_page_attachments(session, base_url, page_id)
        attachments = []
        for attachment in attachment_meta_list:
            file_path = download_attachment(session, base_url, attachment, title, page_id, attach_dir)
            if file_path:
                attachments.append({
                    "file_path": file_path,
                    "filename": os.path.basename(file_path)
                })
        # Recurse into the child's children
        child_tree = fetch_page_tree(session, base_url, page_id, attach_dir)
        page_entry = {
            "id": page_id,
            "title": title,
            "body": page_data.get("body", ""),      # page content in storage format
            "attachments": attachments,             # list of downloaded attachment info
            "children": child_tree                  # nested children
        }
        tree.append(page_entry)
    return tree

def fetch_page_with_children(session, base_url, page_id, attach_dir):
    """
    Fetch a single page (including the parent page itself) along with all its children recursively.
    Returns a dictionary containing the page and its nested children.
    """
    # Fetch the page content (storage format)
    page_data = get_page_content(session, base_url, page_id)
    title = page_data.get("title")
    
    # Fetch attachments for the page and download each one
    attachment_meta_list = get_page_attachments(session, base_url, page_id)
    attachments = []
    for attachment in attachment_meta_list:
        file_path = download_attachment(session, base_url, attachment, title, page_id, attach_dir)
        if file_path:
            attachments.append({
                "file_path": file_path,
                "filename": os.path.basename(file_path)
            })
    
    # Fetch all children recursively
    children = fetch_page_tree(session, base_url, page_id, attach_dir)
    
    return {
        "id": page_id,
        "title": title,
        "body": page_data.get("body", ""),      # page content in storage format
        "attachments": attachments,             # list of downloaded attachment info
        "children": children                    # nested children
    }

def unlock_page(session, base_url, page_id):
    """
    Remove restrictions/locks from a page to ensure it's editable.
    Uses the Confluence REST API v1 to remove page restrictions.
    This ensures pages created via API are editable by all users with space permissions.
    """
    # Remove all restrictions for both read (view) and write (edit) operations
    # This ensures the page inherits permissions from the space instead of having page-level restrictions
    
    operations = ["read", "write"]
    for operation in operations:
        restrictions_url = f"{base_url}/rest/api/content/{page_id}/restriction/byOperation/{operation}"
        try:
            resp = session.request("DELETE", restrictions_url, timeout=30)
            # 200/204 = success, 404 = no restrictions exist (also fine)
            if resp.status_code not in [200, 204, 404]:
                # Don't fail if we can't remove restrictions - might be permission issue
                pass
        except Exception:
            # Ignore errors - restrictions might not exist or API might not support this
            pass

def create_page(session, base_url, space_id, parent_id, title, body_storage):
    """
    Create a published page in the destination Confluence. Returns the new page's content ID.
    Uses REST API v2 to create a page with given space, parent, title, and storage-format body content.
    Pages are created with status "current" (published), not as drafts.
    If a page with the same title already exists, retries with a timestamp appended to the title.
    """
    url = f"{base_url}/api/v2/pages"
    original_title = title
    max_retries = 3
    retry_count = 0
    
    while retry_count <= max_retries:
        current_title = title
        payload = {
            "spaceId": str(space_id),
            "status": "current",       # "current" = published page (not draft)
            "title": current_title,
            "body": {
                "representation": "storage",
                "value": body_storage
            }
        }
        
        # Add parent if specified - v2 API uses parentId
        if parent_id:
            payload["parentId"] = str(parent_id)
        
        try:
            if retry_count == 0:
                print(f"Creating page '{current_title}' in destination...")
            else:
                print(f"Retrying with modified title '{current_title}' (attempt {retry_count})...")
            
            resp = session.request("POST", url, json=payload, timeout=30)
            
            # Handle rate limiting
            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", "5"))
                print(f"Rate limit hit. Sleeping for {retry_after} seconds...")
                time.sleep(retry_after)
                continue  # Retry the same request
            
            # Check for duplicate title errors (typically 400 Bad Request or 409 Conflict)
            if resp.status_code in [400, 409]:
                error_text = resp.text.lower()
                # Check if error is related to duplicate title/page already exists
                if any(keyword in error_text for keyword in ["already exists", "duplicate", "conflict", "title"]):
                    if retry_count < max_retries:
                        # Generate timestamp and append to title
                        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                        title = f"{original_title} ({timestamp})"
                        retry_count += 1
                        print(f"Page '{current_title}' already exists. Retrying with timestamp: '{title}'")
                        continue
                    else:
                        raise Exception(f"Failed to create page after {max_retries} retries. Last error: {resp.status_code} {resp.text}")
            
            # If other error, raise exception
            if resp.status_code >= 400:
                raise Exception(f"Request failed: POST {url} -> {resp.status_code} {resp.text}")
            
            # Success!
            new_page = resp.json()
            page_id = new_page.get("id")
            page_status = new_page.get("status", "unknown")
            page_version = new_page.get("version", {}).get("number", "unknown")
            
            # Verify the page was created as published
            if page_status != "current":
                print(f"⚠ Warning: Page '{current_title}' was created with status '{page_status}' instead of 'current' (published)")
                # Try to fix it by updating the page status using v2 API
                try:
                    update_url = f"{base_url}/api/v2/pages/{page_id}"
                    update_payload = {
                        "id": page_id,
                        "status": "current",
                        "title": current_title,
                        "version": {
                            "number": int(page_version) if isinstance(page_version, (int, str)) and str(page_version).isdigit() else 1
                        }
                    }
                    update_resp = session.request("PUT", update_url, json=update_payload, timeout=30)
                    if update_resp.status_code == 200:
                        print(f"  ✓ Fixed: Updated page status to 'current' (published)")
                    else:
                        print(f"  ⚠ Could not update page status: {update_resp.status_code}")
                except Exception as e:
                    print(f"  ⚠ Could not update page status: {str(e)}")
            else:
                if retry_count > 0:
                    print(f"✓ Successfully created published page with modified title: '{current_title}' (version {page_version})")
                else:
                    print(f"✓ Successfully created published page: '{current_title}' (version {page_version})")
            
            # Ensure page is editable by removing any restrictions/locks
            # This is important because API-created pages might be locked by default
            try:
                unlock_page(session, base_url, page_id)
            except Exception as e:
                print(f"⚠ Warning: Could not ensure page is unlocked (this may not be critical): {str(e)}")
            
            # Double-check the page is published by fetching it using v2 API
            try:
                verify_url = f"{base_url}/api/v2/pages/{page_id}"
                verify_resp = session.request("GET", verify_url, timeout=30)
                if verify_resp.status_code == 200:
                    verified_page = verify_resp.json()
                    verified_status = verified_page.get("status", "unknown")
                    if verified_status != "current":
                        print(f"⚠ Warning: Page verification shows status '{verified_status}' instead of 'current'")
            except Exception:
                pass  # Ignore verification errors
            
            return page_id, current_title
            
        except Exception as e:
            # If it's not a duplicate title error, re-raise
            if "already exists" not in str(e).lower() and "duplicate" not in str(e).lower():
                raise
            # Otherwise, try with timestamp
            if retry_count < max_retries:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                title = f"{original_title} ({timestamp})"
                retry_count += 1
                print(f"Page '{current_title}' already exists. Retrying with timestamp: '{title}'")
                continue
            else:
                raise Exception(f"Failed to create page after {max_retries} retries. Error: {str(e)}")
    
    raise Exception(f"Failed to create page '{original_title}' after {max_retries} retries")

def upload_attachment_to_page(session, base_url, page_id, file_path):
    """
    Upload a file as an attachment to the specified page (page_id) on the destination Confluence.
    Uses the Confluence REST API (v1 endpoint for attachments) with a multipart/form-data request.
    Properly handles binary files like PNG images.
    """
    url = f"{base_url}/rest/api/content/{page_id}/child/attachment"
    file_name = os.path.basename(file_path)
    
    # Determine content type based on file extension
    content_type, _ = mimetypes.guess_type(file_path)
    if not content_type:
        # Default to application/octet-stream if we can't determine the type
        content_type = "application/octet-stream"
    
    print(f"Uploading attachment '{file_name}' (type: {content_type}) to page ID {page_id}...")
    
    # Read the file into memory to ensure it's fully available for the request
    with open(file_path, "rb") as f:
        file_content = f.read()
    
    # Prepare the file for upload with proper content type
    files = {"file": (file_name, file_content, content_type)}
    data = {"minorEdit": "true"}  # mark as minor edit to avoid sending notifications
    
    # This endpoint requires a special header to bypass XSRF check for multipart form data
    session.headers.update({"X-Atlassian-Token": "nocheck"})
    
    try:
        resp = confluence_request(session, "POST", url, files=files, data=data)
    finally:
        # Remove the header after use to avoid affecting other requests
        session.headers.pop("X-Atlassian-Token", None)
    
    if resp.status_code >= 400:
        raise Exception(f"Attachment upload failed: {resp.status_code} - {resp.text}")
    
    print(f"✓ Successfully uploaded attachment '{file_name}'")

def count_pages_in_tree(pages_tree):
    """
    Recursively count the total number of pages in the tree structure.
    """
    count = len(pages_tree)
    for page in pages_tree:
        if page.get("children"):
            count += count_pages_in_tree(page["children"])
    return count

def save_migration_data(pages_tree, metadata=None, data_file="migration_data.json"):
    """
    Save the fetched page tree and metadata to a JSON file for later publishing.
    This allows step 1 (read) to be run separately from step 2 (publish).
    """
    data = {
        "metadata": metadata or {},
        "pages_tree": pages_tree,
        "saved_at": datetime.now().isoformat()
    }
    with open(data_file, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"Migration data saved to {data_file}")
    return data_file

def load_migration_data(data_file="migration_data.json"):
    """
    Load the previously saved migration data from JSON file.
    """
    if not os.path.exists(data_file):
        raise FileNotFoundError(f"Migration data file not found: {data_file}. Please run step 1 (read) first.")
    
    with open(data_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    
    print(f"Loaded migration data from {data_file} (saved at: {data.get('saved_at', 'unknown')})")
    return data.get("pages_tree", []), data.get("metadata", {})

def recreate_pages(session, base_url, space_id, dest_parent_id, pages_tree):
    """
    Recreate pages (with hierarchy) on the destination Confluence.
    Iterates through the pages_tree structure, creates each page, uploads its attachments,
    then recurses into its children.
    """
    for page in pages_tree:
        title = page["title"]
        body = page["body"]

        # Step 1: Create a blank page first to get a stable page ID.
        # We use a placeholder body because an empty body can sometimes cause issues.
        placeholder_body = "<p>Page content is being migrated...</p>"
        new_page_id, final_title = create_page(session, base_url, space_id, dest_parent_id, title, placeholder_body)

        # Step 2: Update the page with the actual content.
        try:
            update_page_content(session, base_url, new_page_id, final_title, body)
            print(f"✓ Successfully updated page '{final_title}' with final content.")
        except Exception as e:
            print(f"⚠ Warning: Could not update page '{final_title}' with final content. It may be blank. Error: {str(e)}")

        # Step 3: Upload all attachments for this page.
        for attachment in page["attachments"]:
            upload_attachment_to_page(session, base_url, new_page_id, attachment["file_path"])

        # Step 4: If this page has children, recurse to create them under the new page.
        if page["children"]:
            recreate_pages(session, base_url, space_id, new_page_id, page["children"])

def update_page_content(session, base_url, page_id, title, body_storage):
    """
    Update an existing page with new content (body). This is used to finalize the page creation.
    Uses REST API v2 following the official documentation format.
    """
    # First, get the current version of the page using v2 API
    page_url = f"{base_url}/api/v2/pages/{page_id}"
    resp = confluence_request(session, "GET", page_url)
    page_data = resp.json()
    current_version = page_data.get("version", {}).get("number", 1)

    # Now, update the page with the new body and incremented version number using v2 API
    update_url = f"{base_url}/api/v2/pages/{page_id}"
    payload = {
        "id": page_id,
        "status": "current",
        "title": title,
        "body": {
            "representation": "storage",
            "value": body_storage
        },
        "version": {
            "number": current_version + 1
        }
    }
    
    update_resp = confluence_request(session, "PUT", update_url, json=payload)
    if update_resp.status_code != 200:
        raise Exception(f"Failed to update page content: {update_resp.status_code} - {update_resp.text}")

def step1_read_all(config):
    """
    STEP 1: Read all pages, content, and attachments from source Confluence.
    This is a dry-run step that doesn't modify the destination.
    Saves all data to a JSON file for later publishing.
    
    Args:
        config: Configuration dictionary with all settings
    """
    print("=" * 60)
    print("STEP 1: READING ALL PAGES FROM SOURCE (DRY RUN)")
    print("=" * 60)
    
    # Normalize base URL (remove trailing slash)
    source_base_url = config["source_base_url"].rstrip("/")
    attach_dir = config.get("attach_dir", "attachments_download")
    data_file = config.get("data_file", "migration_data.json")
    
    # Create attachments directory
    os.makedirs(attach_dir, exist_ok=True)
    
    # Create source session
    source_session = create_session(
        auth_email=config.get("source_api_email"),
        auth_token=config.get("source_api_token"),
        use_bearer_token=config.get("source_use_bearer_token", False)
    )
    
    # Fetch the parent page itself along with all its children from source Confluence
    print(f"\nFetching parent page and all children from source Confluence (parent page ID: {config['source_parent_page_id']})...")
    parent_page = fetch_page_with_children(source_session, source_base_url, config["source_parent_page_id"], attach_dir)
    
    # Wrap the parent page in a list to maintain consistent structure
    pages_tree = [parent_page]
    
    # Count total pages (including parent)
    total_pages = count_pages_in_tree(pages_tree)
    print(f"\n✓ Fetched parent page: '{parent_page['title']}'")
    print(f"✓ Fetched {len(parent_page.get('children', []))} direct child pages")
    print(f"✓ Total pages in hierarchy (including parent): {total_pages}")
    
    # Count attachments
    def count_attachments(pages):
        count = 0
        for page in pages:
            count += len(page.get("attachments", []))
            if page.get("children"):
                count += count_attachments(page["children"])
        return count
    
    total_attachments = count_attachments(pages_tree)
    print(f"✓ Total attachments: {total_attachments}")
    
    # Save the data for step 2
    metadata = {
        "source_base_url": source_base_url,
        "source_parent_page_id": config["source_parent_page_id"],
        "source_parent_page_title": parent_page["title"],
        "total_pages": total_pages,
        "total_attachments": total_attachments,
        "top_level_pages": len(pages_tree),
        "includes_parent_page": True
    }
    
    save_migration_data(pages_tree, metadata, data_file)
    
    print("\n" + "=" * 60)
    print("STEP 1 COMPLETED: All data has been read and saved.")
    print("You can now review the data before running STEP 2 (publish).")
    print("=" * 60)
    return pages_tree

def step2_publish_all(config, dry_run=False):
    """
    STEP 2: Publish all pages and attachments to destination Confluence.
    Loads data from the JSON file created in step 1.
    
    Args:
        config: Configuration dictionary with all settings
        dry_run: If True, only simulates the publishing without actually creating pages.
    """
    print("=" * 60)
    if dry_run:
        print("STEP 2: DRY RUN - SIMULATING PUBLISH (NO CHANGES WILL BE MADE)")
    else:
        print("STEP 2: PUBLISHING ALL PAGES TO DESTINATION")
    print("=" * 60)
    
    # Normalize base URL (remove trailing slash)
    dest_base_url = config["dest_base_url"].rstrip("/")
    data_file = config.get("data_file", "migration_data.json")
    
    # Load the migration data from step 1
    pages_tree, metadata = load_migration_data(data_file)
    
    print(f"\nLoaded migration data:")
    print(f"  - Total pages: {metadata.get('total_pages', 'unknown')}")
    print(f"  - Total attachments: {metadata.get('total_attachments', 'unknown')}")
    if metadata.get('includes_parent_page'):
        print(f"  - Includes parent page: '{metadata.get('source_parent_page_title', 'unknown')}'")
    
    if dry_run:
        print("\n[DRY RUN MODE] Would publish the following pages:")
        def print_page_tree(pages, indent=0):
            for page in pages:
                prefix = "  " * indent
                is_parent = indent == 0 and metadata.get('includes_parent_page', False)
                marker = "[PARENT] " if is_parent else ""
                print(f"{prefix}- {marker}{page['title']} (ID: {page['id']})")
                if page.get("attachments"):
                    print(f"{prefix}  Attachments: {len(page['attachments'])}")
                if page.get("children"):
                    print_page_tree(page["children"], indent + 1)
        print_page_tree(pages_tree)
        print("\n[DRY RUN MODE] No actual changes were made to the destination.")
        return
    
    # Create destination session
    dest_session = create_session(
        auth_email=config.get("dest_api_email"),
        auth_token=config.get("dest_api_token"),
        use_bearer_token=config.get("dest_use_bearer_token", False)
    )
    
    # Determine the destination space ID and where to create the parent page
    dest_space_id = None
    dest_parent_page_id = config.get("dest_parent_page_id")
    dest_space_key = config.get("dest_space_key")
    includes_parent = metadata.get('includes_parent_page', False)
    
    if dest_parent_page_id:
        print(f"\nFetching destination parent page info (ID: {dest_parent_page_id})...")
        dest_page_info_url = f"{dest_base_url}/api/v2/pages/{dest_parent_page_id}"
        resp = confluence_request(dest_session, "GET", dest_page_info_url)
        dest_page_info = resp.json()
        dest_space_id = dest_page_info.get("spaceId")
        if not dest_space_id:
            raise Exception("Destination parent page spaceId not found.")
        print(f"✓ Destination space ID: {dest_space_id}")
    elif dest_space_key:
        print(f"\nLooking up destination space ID for key: {dest_space_key}...")
        dest_space_id = get_space_id_by_key(dest_session, dest_base_url, dest_space_key)
        if not dest_space_id:
            raise Exception("Could not retrieve space ID for key: " + dest_space_key)
        print(f"✓ Destination space ID: {dest_space_id}")
    else:
        raise Exception("No destination parent page ID or space key specified for page creation.")
    
    # Recreate pages and attachments on destination Confluence
    print(f"\nPublishing pages to destination Confluence...")
    print(f"  - Destination: {dest_base_url}")
    print(f"  - Space ID: {dest_space_id}")
    if includes_parent:
        print(f"  - Will create parent page under: {dest_parent_page_id or 'space root'}")
        print(f"  - Parent page will contain {len(pages_tree[0].get('children', []))} direct children")
    else:
        print(f"  - Parent page ID: {dest_parent_page_id or 'space root'}")
    print(f"\n  Note: Pages will be created as published and editable.")
    print(f"  If you cannot edit pages, check:")
    print(f"    1. Your user has 'Edit' permission in the destination space")
    print(f"    2. Parent pages don't have edit restrictions")
    print(f"    3. Space permissions allow editing")
    
    # If the migration includes the parent page, create it first under the destination parent/space root
    # Then create all its children under the newly created parent page
    recreate_pages(dest_session, dest_base_url, dest_space_id, dest_parent_page_id, pages_tree)
    
    print("\n" + "=" * 60)
    print("STEP 2 COMPLETED: All pages have been published successfully!")
    print("=" * 60)
    print("\nNote: If you cannot edit the created pages, ensure:")
    print("  - Your user account has 'Edit' permission in the destination space")
    print("  - No page-level restrictions are set (pages are created without restrictions)")
    print("  - Parent pages don't have restrictions that would affect child pages")
    print("=" * 60)

# -------- Script Execution Starts Here --------

def parse_arguments():
    """
    Parse command-line arguments and return configuration dictionary.
    Also supports environment variables for sensitive data.
    """
    parser = argparse.ArgumentParser(
        description="Confluence Migration Tool - Two-step migration process",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Step 1: Read all pages from source (dry run, safe to test)
  python main.py step1 \\
    --source-url https://source.atlassian.net/wiki \\
    --source-email user@example.com \\
    --source-token YOUR_TOKEN \\
    --source-parent-id 123456
  
  # Step 2: Publish all pages to destination
  python main.py step2 \\
    --dest-url https://dest.atlassian.net/wiki \\
    --dest-email user@example.com \\
    --dest-token YOUR_TOKEN \\
    --dest-parent-id 654321
  
  # Step 2: Dry run (simulate publishing without making changes)
  python main.py step2 --dry-run \\
    --dest-url https://dest.atlassian.net/wiki \\
    --dest-email user@example.com \\
    --dest-token YOUR_TOKEN \\
    --dest-parent-id 654321

Environment Variables:
  You can use environment variables for sensitive data:
  - SOURCE_API_TOKEN or SOURCE_API_EMAIL
  - DEST_API_TOKEN or DEST_API_EMAIL
        """
    )
    
    # Step selection
    parser.add_argument(
        "step",
        choices=["step1", "step2", "read", "publish"],
        help="Migration step to execute: 'step1'/'read' to fetch all data, 'step2'/'publish' to publish to destination"
    )
    
    # Source configuration (required for step1)
    source_group = parser.add_argument_group("Source Configuration (required for step1)")
    source_group.add_argument(
        "--source-url",
        required=False,
        help="Source Confluence base URL (e.g., https://source.atlassian.net/wiki)"
    )
    source_group.add_argument(
        "--source-email",
        required=False,
        help="Source API email (for basic auth). Can use SOURCE_API_EMAIL env var."
    )
    source_group.add_argument(
        "--source-token",
        required=False,
        help="Source API token. Can use SOURCE_API_TOKEN env var."
    )
    source_group.add_argument(
        "--source-use-bearer",
        action="store_true",
        help="Use Bearer token authentication for source (instead of Basic Auth)"
    )
    source_group.add_argument(
        "--source-parent-id",
        required=False,
        help="Source parent page ID whose children will be migrated"
    )
    
    # Destination configuration (required for step2)
    dest_group = parser.add_argument_group("Destination Configuration (required for step2)")
    dest_group.add_argument(
        "--dest-url",
        required=False,
        help="Destination Confluence base URL (e.g., https://dest.atlassian.net/wiki)"
    )
    dest_group.add_argument(
        "--dest-email",
        required=False,
        help="Destination API email (for basic auth). Can use DEST_API_EMAIL env var."
    )
    dest_group.add_argument(
        "--dest-token",
        required=False,
        help="Destination API token. Can use DEST_API_TOKEN env var."
    )
    dest_group.add_argument(
        "--dest-use-bearer",
        action="store_true",
        help="Use Bearer token authentication for destination (instead of Basic Auth)"
    )
    dest_group.add_argument(
        "--dest-parent-id",
        required=False,
        help="Destination parent page ID under which pages will be created"
    )
    dest_group.add_argument(
        "--dest-space-key",
        required=False,
        help="Destination space key (alternative to dest-parent-id, creates pages at space root)"
    )
    
    # Optional configuration
    parser.add_argument(
        "--data-file",
        default="migration_data.json",
        help="File to store/load migration data (default: migration_data.json)"
    )
    parser.add_argument(
        "--attach-dir",
        default="attachments_download",
        help="Directory to store downloaded attachments (default: attachments_download)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="For step2: simulate publishing without making actual changes (only works with step2)"
    )
    
    args = parser.parse_args()
    
    # Build configuration dictionary
    config = {}
    
    # Source configuration
    if args.step in ["step1", "read"]:
        if not args.source_url:
            parser.error("--source-url is required for step1")
        if not args.source_parent_id:
            parser.error("--source-parent-id is required for step1")
        
        config["source_base_url"] = args.source_url
        config["source_parent_page_id"] = args.source_parent_id
        config["source_api_email"] = args.source_email or os.getenv("SOURCE_API_EMAIL")
        config["source_api_token"] = args.source_token or os.getenv("SOURCE_API_TOKEN")
        config["source_use_bearer_token"] = args.source_use_bearer
        
        if not config["source_api_token"]:
            parser.error("--source-token or SOURCE_API_TOKEN environment variable is required for step1")
    
    # Destination configuration
    if args.step in ["step2", "publish"]:
        if not args.dest_url:
            parser.error("--dest-url is required for step2")
        if not args.dest_parent_id and not args.dest_space_key:
            parser.error("--dest-parent-id or --dest-space-key is required for step2")
        
        config["dest_base_url"] = args.dest_url
        config["dest_parent_page_id"] = args.dest_parent_id
        config["dest_space_key"] = args.dest_space_key
        config["dest_api_email"] = args.dest_email or os.getenv("DEST_API_EMAIL")
        config["dest_api_token"] = args.dest_token or os.getenv("DEST_API_TOKEN")
        config["dest_use_bearer_token"] = args.dest_use_bearer
        
        if not config["dest_api_token"]:
            parser.error("--dest-token or DEST_API_TOKEN environment variable is required for step2")
    
    # Common configuration
    config["data_file"] = args.data_file
    config["attach_dir"] = args.attach_dir
    
    return config, args

def main():
    """
    Main entry point with command-line argument parsing.
    """
    try:
        config, args = parse_arguments()
        
        if args.step in ["step1", "read"]:
            # Step 1: Read all (dry run)
            step1_read_all(config)
        
        elif args.step in ["step2", "publish"]:
            # Step 2: Publish all
            step2_publish_all(config, dry_run=args.dry_run)
        
    except argparse.ArgumentError as e:
        print(f"\n❌ Argument error: {str(e)}")
        return 1
    except Exception as e:
        print(f"\n❌ Error during migration: {str(e)}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0

if __name__ == "__main__":
    exit(main())
