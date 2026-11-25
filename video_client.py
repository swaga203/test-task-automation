import os
import time
import requests


def WaitForJob(server_url: str, job_id: int, timeout: float = 180.0, poll_interval: float = 1.0) -> dict:
    """Polls GET /jobs/<id> until zoom_status reaches a terminal state or timeout."""
    url = f"{server_url.rstrip('/')}/jobs/{job_id}"
    deadline = time.monotonic() + timeout
    last_payload: dict = {}
    while time.monotonic() < deadline:
        response = requests.get(url)
        if response.status_code != 200:
            raise Exception(f"Failed to check job {job_id}: {response.status_code} - {response.text}")
        last_payload = response.json()
        status = last_payload.get("zoom_status")
        if status in ("done", "skipped", "failed"):
            return last_payload
        time.sleep(poll_interval)
    return last_payload


def UploadVideo(
    server_url: str,
    video_path: str,
    company_name: str,
    sidecar_path: str | None = None,
    wait_for_zoom: bool = True,
    timeout: float = 180.0,
) -> str:
    """Uploads a video file (and optional .zoom.json sidecar) to the server and returns its URL."""
    url = f"{server_url.rstrip('/')}/upload"
    if not os.path.exists(video_path):
        raise FileNotFoundError(f"Video file not found at {video_path}")

    resolved_sidecar = sidecar_path or f"{video_path}.zoom.json"
    has_sidecar = os.path.exists(resolved_sidecar)

    with open(video_path, "rb") as vf:
        files = {"file": (os.path.basename(video_path), vf)}
        data = {"company_name": company_name}
        if has_sidecar:
            with open(resolved_sidecar, "rb") as sf:
                files["sidecar"] = (os.path.basename(resolved_sidecar), sf)
                response = requests.post(url, files=files, data=data)
        else:
            response = requests.post(url, files=files, data=data)

    if response.status_code == 200:
        res_json = response.json()
        if wait_for_zoom and res_json.get("auto_process") and res_json.get("id") is not None:
            job = WaitForJob(server_url, int(res_json["id"]), timeout=timeout)
            if job.get("zoom_status") == "failed":
                print(f"Warning: zoom processing failed on server: {job.get('zoom_error')}")
            return job.get("processed_video_url") or res_json.get("video_url")
        return res_json.get("processed_video_url") or res_json.get("video_url")
    else:
        raise Exception(f"Failed to upload video: {response.status_code} - {response.text}")


def ProcessVideo(server_url: str, job_id: int) -> dict:
    """Triggers zoom post-processing for an uploaded video job."""
    url = f"{server_url.rstrip('/')}/jobs/{job_id}/process"
    response = requests.post(url)
    if response.status_code == 200:
        return response.json()
    raise Exception(f"Failed to process video job {job_id}: {response.status_code} - {response.text}")


def GetVideoURL(server_url: str, company_name: str) -> str:
    """Returns the video URL (preferring processed_video_url if available) for the given company name."""
    url = f"{server_url.rstrip('/')}/get_video_url"
    params = {"company_name": company_name}
    response = requests.get(url, params=params)

    if response.status_code == 200:
        res_json = response.json()
        return res_json.get("processed_video_url") or res_json.get("video_url")
    elif response.status_code == 404:
        raise Exception(f"Company '{company_name}' not found on server.")
    else:
        raise Exception(f"Failed to get video URL: {response.status_code} - {response.text}")
