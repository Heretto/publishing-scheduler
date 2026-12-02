import { Injectable } from '@angular/core';
import { ApiService } from './api.service';
import { Observable } from 'rxjs';

export interface PublishResult {
  id: string;
  status: string;
  fileId: string;
  _scenario: string;
  _locale: string;
  [key: string]: unknown;
}

export interface JobResponsePayload {
  results?: PublishResult[];
  errors?: string[];
  /** Things that did not stop the run but deserve a look, e.g. a map published without a translation. */
  warnings?: string[];
}

/** One publish in Heretto, as last reported by the publish status poller. */
export interface PublishJobState {
  fileId: string;
  publishId: string;
  documentName: string;
  /** SUBMITTED until polled, then Heretto's ADDED / QUEUED / IN_PROGRESS / WAITING / DONE. */
  state: string;
  /** SUCCESS or FAIL; only set once state is DONE. */
  result: string | null;
  message: string;
}

export interface Job {
  id: string;
  schedule_id: string;
  schedule_name: string | null;
  status: string;
  trigger_type: string;
  started_at: string;
  completed_at: string | null;
  heretto_job_id: string | null;
  request_payload: {
    scenarios?: string[];
    locales?: string[];
    documentIds?: string[];
    parameters?: Record<string, unknown>[];
    scenarioNames?: Record<string, string>;
    documentNames?: Record<string, string>;
  };
  response_payload: JobResponsePayload;
  publish_jobs?: PublishJobState[];
  error: string | null;
}

export interface JobListResponse {
  data: Job[];
  total: number;
  page: number;
  limit: number;
  totalPages: number;
}

@Injectable({ providedIn: 'root' })
export class JobService {
  constructor(private api: ApiService) {}

  getAll(params?: { page?: string; limit?: string; schedule_id?: string; status?: string }): Observable<JobListResponse> {
    return this.api.get<JobListResponse>('/jobs/', params as Record<string, string>);
  }

  getById(id: string): Observable<Job> {
    return this.api.get<Job>(`/jobs/${id}`);
  }
}
