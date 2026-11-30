import { Injectable } from '@angular/core';
import { ApiService } from './api.service';
import { Observable } from 'rxjs';

export interface SFTPConfig {
  host: string;
  port: number;
  username: string;
  password: string;
  remote_path: string;
  host_key: string;
  filename_template?: string;
  named_folder?: boolean;
}

export interface S3Config {
  bucket: string;
  prefix: string;
  region: string;
  access_key_id: string;
  secret_access_key: string;
  filename_template?: string;
  named_folder?: boolean;
}

export interface DeliveryTarget {
  id: string;
  schedule_id: string;
  type: 'sftp' | 's3';
  config: SFTPConfig | S3Config;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface UpsertDeliveryTargetInput {
  type: 'sftp' | 's3';
  enabled: boolean;
  // SFTP
  host?: string;
  port?: number;
  username?: string;
  password?: string;
  remote_path?: string;
  host_key?: string;
  // S3
  bucket?: string;
  prefix?: string;
  region?: string;
  access_key_id?: string;
  secret_access_key?: string;
  // Both: how the delivered ZIP is named (empty = default naming)
  filename_template?: string;
  // Both: put the files in a folder named after the bundle instead of ot-output/<format>/
  named_folder?: boolean;
}

export interface Schedule {
  id: string;
  name: string;
  description: string;
  cron_expression: string;
  scenario_ids: string[];
  deployment_id: string;
  document_ids: string[];
  folder_ids: string[];
  document_releases: Record<string, string>;
  enabled: boolean;
  branch: string;
  locales: string[];
  publish_parameters: Record<string, unknown>[][];
  last_run_at: string | null;
  last_run_status: string | null;
  consecutive_failures: number | null;
  next_run_time: string | null;
  required_status: string | null;
  created_at: string;
  updated_at: string;
}

export interface CreateScheduleInput {
  name: string;
  description?: string;
  cron_expression: string;
  scenario_ids: string[];
  deployment_id: string;
  document_ids?: string[];
  folder_ids?: string[];
  document_releases?: Record<string, string>;
  enabled?: boolean;
  branch?: string;
  locales?: string[];
  publish_parameters?: Record<string, unknown>[][];
}

@Injectable({ providedIn: 'root' })
export class ScheduleService {
  constructor(private api: ApiService) {}

  getAll(): Observable<Schedule[]> {
    return this.api.get<Schedule[]>('/schedules/');
  }

  getById(id: string): Observable<Schedule> {
    return this.api.get<Schedule>(`/schedules/${id}`);
  }

  create(input: CreateScheduleInput): Observable<Schedule> {
    return this.api.post<Schedule>('/schedules/', input);
  }

  update(id: string, input: Partial<CreateScheduleInput>): Observable<Schedule> {
    return this.api.put<Schedule>(`/schedules/${id}`, input);
  }

  delete(id: string): Observable<void> {
    return this.api.delete(`/schedules/${id}`);
  }

  toggle(id: string, enabled: boolean): Observable<Schedule> {
    return this.api.patch<Schedule>(`/schedules/${id}/toggle`, { enabled });
  }

  trigger(id: string): Observable<unknown> {
    return this.api.post(`/schedules/${id}/trigger`, {});
  }

  getDeliveryTarget(scheduleId: string): Observable<DeliveryTarget> {
    return this.api.get<DeliveryTarget>(`/schedules/${scheduleId}/delivery-target`);
  }

  upsertDeliveryTarget(scheduleId: string, input: UpsertDeliveryTargetInput): Observable<DeliveryTarget> {
    return this.api.put<DeliveryTarget>(`/schedules/${scheduleId}/delivery-target`, input);
  }

  deleteDeliveryTarget(scheduleId: string): Observable<void> {
    return this.api.delete(`/schedules/${scheduleId}/delivery-target`);
  }
}
