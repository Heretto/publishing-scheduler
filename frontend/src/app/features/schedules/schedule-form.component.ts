import { Component, OnInit, DestroyRef, inject, ChangeDetectionStrategy } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { catchError, forkJoin, map, of, shareReplay } from 'rxjs';

import { ReactiveFormsModule, FormBuilder, FormControl, FormGroup, Validators, AbstractControl } from '@angular/forms';
import { ActivatedRoute, Router, RouterModule } from '@angular/router';
import { MatFormFieldModule } from '@angular/material/form-field';
import { MatInputModule } from '@angular/material/input';
import { MatSelectModule } from '@angular/material/select';
import { MatButtonModule } from '@angular/material/button';
import { MatCheckboxModule } from '@angular/material/checkbox';
import { MatIconModule } from '@angular/material/icon';
import { MatDialog, MatDialogModule } from '@angular/material/dialog';
import { BUNDLE_FILENAME_TOKENS, collisionWarning, previewBundleFilename, templateError } from './bundle-filename';
import { ScheduleService, Schedule, DeliveryTarget, SFTPConfig, S3Config } from '../../core/services/schedule.service';
import { HerettoService, Deployment, Scenario, CcmsBranch, ScenarioParameter, CcmsLocale, CcmsRelease } from '../../core/services/heretto.service';
import { NotificationService } from '../../core/services/notification.service';
import { ApiService } from '../../core/services/api.service';
import { CronBuilderComponent } from '../../shared/components/cron-builder/cron-builder.component';
import {
  HerettoFile, HerettoFolder, HopHerettoFileFieldComponent, HopHerettoService, openHerettoFileBrowser,
  openHerettoFolderBrowser,
} from '@heretto/hop-ui';

function validFilenameTemplate(control: AbstractControl) {
  const error = templateError(control.value ?? '');
  return error ? { filenameTemplate: error } : null;
}

function requireNonEmpty(control: AbstractControl) {
  return Array.isArray(control.value) && control.value.length > 0 ? null : { required: true };
}

@Component({
    selector: 'app-schedule-form',
    imports: [
    ReactiveFormsModule,
    RouterModule,
    MatFormFieldModule,
    MatInputModule,
    MatSelectModule,
    MatButtonModule,
    MatCheckboxModule,
    MatIconModule,
    MatDialogModule,
    CronBuilderComponent,
    HopHerettoFileFieldComponent,
],
    template: `
    <!-- Page banner -->
    <div class="page-banner">
      <div class="banner-breadcrumb">
        <a routerLink="/schedules" class="bc-link">Schedules</a>
        @if (isEdit && scheduleName) {
          <mat-icon class="bc-sep">chevron_right</mat-icon>
          <a [routerLink]="['/schedules', scheduleId]" class="bc-link">{{ scheduleName }}</a>
        }
        <mat-icon class="bc-sep">chevron_right</mat-icon>
        <span class="bc-current">{{ isEdit ? 'Edit Schedule' : 'New Schedule' }}</span>
      </div>
      <div class="banner-row">
        <div class="banner-left">
          <h1 class="banner-title">{{ isEdit ? 'Edit Schedule' : 'New Schedule' }}</h1>
          <span class="banner-subtitle">{{ isEdit ? 'Update the configuration for this publishing schedule.' : 'Define the documents, cadence, and publishing settings for a new schedule.' }}</span>
        </div>
      </div>
    </div>
    
    <!-- Form card -->
    <div class="sn-card sn-form-card" style="margin-top: 20px;">
      <form [formGroup]="form" (ngSubmit)="onSubmit()">
    
        <!-- GENERAL section -->
        <div class="form-section-header">
          <span class="form-section-title">General</span>
        </div>
        <div class="form-section-body">
          <mat-form-field appearance="outline" class="full-width">
            <mat-label>Name</mat-label>
            <input matInput formControlName="name">
            @if (form.get('name')?.hasError('required')) {
              <mat-error>Name is required</mat-error>
            }
          </mat-form-field>
          <mat-form-field appearance="outline" class="full-width">
            <mat-label>Description</mat-label>
            <textarea matInput formControlName="description" rows="2"></textarea>
          </mat-form-field>
        </div>
    
        <!-- SCHEDULE section -->
        <div class="form-section-header">
          <span class="form-section-title">Schedule</span>
        </div>
        <div class="form-section-body">
          <div class="full-width cron-section">
            <label class="cron-label">Recurrence</label>
            <app-cron-builder formControlName="cron_expression"></app-cron-builder>
            @if (form.get('cron_expression')?.touched && form.get('cron_expression')?.hasError('required')) {
              <div class="mat-error cron-error">
                Schedule is required
              </div>
            }
          </div>
        </div>
    
        <!-- CONTENT section -->
        <div class="form-section-header">
          <span class="form-section-title">Content</span>
        </div>
        <div class="form-section-body">
          @if (branches.length > 0) {
            <mat-form-field appearance="outline" class="full-width">
              <mat-label>Branch</mat-label>
              <mat-select formControlName="branch">
                @for (b of branches; track b) {
                  <mat-option [value]="b.name">{{ b.name }}</mat-option>
                }
              </mat-select>
            </mat-form-field>
          }
    
          <hop-heretto-file-field class="sources-field" selection="files" label="DITA maps"
              hint="Each map is published by every scenario below." purpose="Choose the maps to publish"
              [accept]="['map']" credentialsLink="/credentials" [formControl]="mapsControl"
              (fileChange)="onMapsChange()"></hop-heretto-file-field>

          @if (hasExcludedMaps) {
            <p class="sources-error" style="margin: 0 0 8px;">Maps with a status excluded in Settings can't be scheduled. Remove them to save.</p>
          }
          @for (m of mapsControl.value; track m.id) {
            <div class="map-release-row">
              <div class="map-card" [class.map-excluded]="isExcluded(m.id)">
                <mat-icon class="map-icon">account_tree</mat-icon>
                <div class="map-info">
                  <div class="map-title-row">
                    <span class="map-title">{{ m.title || m.name }}</span>
                    @if (mapStatuses[m.id]) {
                      <span class="map-status-badge" [class.excluded]="isExcluded(m.id)">
                        {{ mapStatuses[m.id] }}{{ isExcluded(m.id) ? ' · excluded' : '' }}
                      </span>
                    }
                  </div>
                  @if (m.name && m.title && m.name !== m.title) {
                    <span class="map-filename">{{ m.name }}</span>
                  }
                </div>
                <button mat-icon-button type="button" class="map-remove" [attr.aria-label]="'Remove ' + (m.title || m.name)" (click)="removeMap(m.id)">
                  <mat-icon>close</mat-icon>
                </button>
              </div>
              <mat-form-field appearance="outline" subscriptSizing="dynamic" class="release-select">
                <mat-label>Release</mat-label>
                <mat-select [value]="documentReleases[m.id]?.id ?? ''" (openedChange)="$event && loadReleases(m.id)"
                            (selectionChange)="setRelease(m.id, $event.value)">
                  <mat-option value="">Latest (always current)</mat-option>
                  @for (r of releaseOptions(m.id); track r.id) {
                    <mat-option [value]="r.id">{{ r.name }}</mat-option>
                  }
                  @if (releasesLoading[m.id]) {
                    <mat-option disabled>Loading releases…</mat-option>
                  }
                  @if (noReleases(m.id)) {
                    <mat-option disabled>No releases</mat-option>
                  }
                </mat-select>
              </mat-form-field>
            </div>
          }
          <div class="sources-block">
            <div class="param-section-label">Folders</div>
            <p class="sources-hint">Every DITA map directly inside a folder is published, including maps added to it later. Maps with a status excluded in Settings are skipped. Release pinning is not available for folder-sourced maps — they always publish the latest version.</p>
            @for (f of folders; track f.id) {
              <div class="folder-row">
                <mat-icon class="folder-icon">folder</mat-icon>
                <span class="folder-info">
                  <span class="folder-name">{{ f.name }}</span>
                  @if (f.path) {
                    <span class="folder-path">/{{ f.path }}</span>
                  }
                </span>
                <button mat-icon-button type="button" [attr.aria-label]="'Remove folder ' + f.name" (click)="removeFolder(f.id)">
                  <mat-icon>close</mat-icon>
                </button>
              </div>
            }
            <button mat-stroked-button type="button" class="add-folder" (click)="addFolder()">
              <mat-icon>create_new_folder</mat-icon> Add folder…
            </button>
          </div>
    
          <mat-form-field appearance="outline" class="full-width">
            <mat-label>Locale(s)</mat-label>
            <mat-select formControlName="locales" multiple>
              <mat-option value="">Source (original language)</mat-option>
              @for (l of localeOptions; track l) {
                <mat-option [value]="l.code">{{ getLanguageName(l.code) }} ({{ l.code }})</mat-option>
              }
            </mat-select>
            <mat-hint>{{ localeFieldHint }}</mat-hint>
          </mat-form-field>
        </div>
    
        <!-- PUBLISHING section -->
        <div class="form-section-header">
          <span class="form-section-title">Publishing</span>
        </div>
        <div class="form-section-body">
          @if (scenarios.length > 0) {
            <mat-form-field appearance="outline" class="full-width">
              <mat-label>Publishing Scenario(s)</mat-label>
              <mat-select formControlName="scenario_ids" multiple (selectionChange)="onScenarioChange($event.value)">
                @for (s of scenarios; track s) {
                  <mat-option [value]="s.id">{{ s.name }}</mat-option>
                }
              </mat-select>
              @if (selectedScenarioCount > 1) {
                <mat-hint>Output formats shown for first selected scenario</mat-hint>
              }
              @if (form.get('scenario_ids')?.hasError('required')) {
                <mat-error>At least one publishing scenario is required</mat-error>
              }
            </mat-form-field>
          }
    
          @if (scenarioParameters.length > 0) {
            <div class="param-section-label">Output Format(s)</div>
            @for (param of scenarioParameters; track param) {
              <div class="parameter-row">
                @if (param.type === 'file_picker' || param.type === 'file_uuid_picker') {
                  <div class="multi-file-param">
                    <div class="multi-file-label">{{ param.displayName || param.name }}</div>
                    <div class="multi-file-chips">
                      @for (file of getMultiFileValues(param.name); let fi = $index; track fi) {
                        <span class="file-chip">
                          <mat-icon class="chip-icon">insert_drive_file</mat-icon>
                          <span class="chip-name" [title]="file.name">{{ file.name }}</span>
                          <button mat-icon-button type="button" class="chip-remove" (click)="removeFileParam(param.name, fi)">
                            <mat-icon>close</mat-icon>
                          </button>
                        </span>
                      }
                      <button mat-stroked-button type="button" class="browse-btn" (click)="addFileParam(param.name)">
                        <mat-icon>folder_open</mat-icon>
                        {{ getMultiFileValues(param.name).length === 0 ? 'Browse' : 'Add another…' }}
                      </button>
                    </div>
                  </div>
                } @else {
                  @switch (param.type) {
                  @case ('option') {
                    <mat-form-field appearance="outline" class="full-width">
                      <mat-label>{{ param.displayName || param.name }}</mat-label>
                      <mat-select multiple [value]="getOptionParameterValue(param.name)" (selectionChange)="setParameterValue(param.name, $event.value)">
                        @for (opt of param.options; track opt) {
                          <mat-option [value]="opt.value">{{ opt.displayName || opt.value }}</mat-option>
                        }
                      </mat-select>
                    </mat-form-field>
                  }
                  @case ('ref') {
                    <mat-form-field appearance="outline" class="full-width">
                      <mat-label>{{ param.displayName || param.name }}</mat-label>
                      <input matInput [value]="refDisplayValues[param.name] || $any(singleParamValues[param.name]) || ''" readonly>
                    </mat-form-field>
                  }
                  @case ('boolean') {
                    <mat-checkbox
                      [checked]="getParameterValue(param.name) === true || getParameterValue(param.name) === 'true'"
                      [disabled]="scenarioParametersReadOnly"
                      (change)="!scenarioParametersReadOnly && setParameterValue(param.name, $event.checked)">
                      {{ param.displayName || param.name }}
                    </mat-checkbox>
                  }
                  @default {
                    <mat-form-field appearance="outline" class="full-width">
                      <mat-label>{{ param.displayName || param.name }}</mat-label>
                      <input matInput
                        [value]="getParameterValue(param.name) || ''"
                        [readonly]="scenarioParametersReadOnly"
                        (input)="!scenarioParametersReadOnly && setParameterValue(param.name, $any($event.target).value)">
                    </mat-form-field>
                  }
                }
                }
              </div>
            }
            @if (fileParamRunCount > 1) {
              <div class="multi-file-hint">{{ fileParamRunCount }} publish runs per map{{ totalLocaleCount > 1 ? '/locale' : '' }}</div>
            }
          }
    
          <!-- Deployment UI hidden — no API endpoint to trigger deployment publish yet
          <mat-form-field appearance="outline" class="full-width" *ngIf="deployments.length > 0">
            <mat-label>Deployment</mat-label>
            <mat-select formControlName="deployment_id">
              <mat-option *ngFor="let d of deployments" [value]="d.id">{{ d.name }}</mat-option>
            </mat-select>
          </mat-form-field>
          <mat-form-field appearance="outline" class="full-width" *ngIf="deployments.length === 0">
            <mat-label>Deployment ID</mat-label>
            <input matInput formControlName="deployment_id">
            <mat-hint>Enter deployment ID manually (Heretto API unavailable)</mat-hint>
            <mat-error *ngIf="form.get('deployment_id')?.hasError('required')">Deployment is required</mat-error>
          </mat-form-field>
          -->
        </div>
    
        <!-- OPTIONS section -->
        <div class="form-section-header">
          <span class="form-section-title">Options</span>
        </div>
        <div class="form-section-body">
          <mat-checkbox formControlName="enabled">Enable schedule</mat-checkbox>
          <mat-form-field appearance="outline" class="full-width" style="margin-top:14px">
            <mat-label>Required file status (optional)</mat-label>
            <mat-select formControlName="required_status">
              <mat-option [value]="null">— No requirement —</mat-option>
              @for (v of availableStatusValues; track v) {
                <mat-option [value]="v">{{ v }}</mat-option>
              }
            </mat-select>
            <mat-hint>If set, only documents with this status will be published each run. Others are skipped.</mat-hint>
          </mat-form-field>
        </div>
    
        <!-- PUBLISH DELIVERY section -->
        <div class="form-section-header">
          <span class="form-section-title">Publish Delivery</span>
        </div>
        <div class="form-section-body" formGroupName="delivery">
          <mat-checkbox formControlName="enabled">Deliver publish bundles after each job completes</mat-checkbox>
    
          @if (deliveryEnabled) {
            <div class="delivery-config">
              <mat-form-field appearance="outline" class="full-width" style="margin-top:14px">
                <mat-label>Target Type</mat-label>
                <mat-select formControlName="type">
                  <mat-option value="sftp">SFTP</mat-option>
                  <mat-option value="s3">Amazon S3</mat-option>
                </mat-select>
              </mat-form-field>
              <!-- SFTP fields -->
              @if (deliveryType === 'sftp') {
                <div class="delivery-row-two">
                  <mat-form-field appearance="outline" class="delivery-host">
                    <mat-label>Host</mat-label>
                    <input matInput formControlName="sftp_host" placeholder="sftp.example.com">
                  </mat-form-field>
                  <mat-form-field appearance="outline" class="delivery-port">
                    <mat-label>Port</mat-label>
                    <input matInput type="number" formControlName="sftp_port">
                  </mat-form-field>
                </div>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Username</mat-label>
                  <input matInput formControlName="sftp_username" autocomplete="off">
                </mat-form-field>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Password</mat-label>
                  <input matInput type="password" formControlName="sftp_password" autocomplete="new-password">
                  @if (deliveryTargetExists) {
                    <mat-hint>Leave unchanged to keep stored password</mat-hint>
                  }
                </mat-form-field>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Remote Path</mat-label>
                  <input matInput formControlName="sftp_remote_path" placeholder="/">
                  <mat-hint>Directory on the SFTP server where ZIPs will be placed</mat-hint>
                </mat-form-field>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Host Key</mat-label>
                  <textarea matInput formControlName="sftp_host_key" rows="3"
                  placeholder="ssh-ed25519 AAAA..." autocomplete="off"></textarea>
                </mat-form-field>
                <div class="host-key-help">
                  <div class="host-key-help-header" (click)="hostKeyHelpOpen = !hostKeyHelpOpen">
                    <mat-icon class="host-key-help-icon">info</mat-icon>
                    <span>How to obtain the host key</span>
                    <mat-icon class="host-key-chevron">{{ hostKeyHelpOpen ? 'expand_less' : 'expand_more' }}</mat-icon>
                  </div>
                  @if (hostKeyHelpOpen) {
                    <div class="host-key-help-body">
                      <p>The host key verifies the server's identity and prevents man-in-the-middle attacks over the internet.</p>
                      <ol>
                        <li>Run the following command in a terminal, replacing the port and hostname:
                          <pre class="host-key-cmd">ssh-keyscan -p 22 sftp.example.com</pre>
                        </li>
                        <li>The output contains one line per key type. Prefer <code>ssh-ed25519</code> if present, otherwise use <code>ecdsa-sha2-*</code> or <code>ssh-rsa</code>.</li>
                        <li>Paste the full line (e.g. <code>ssh-ed25519 AAAA…</code>) into the Host Key field above.</li>
                      </ol>
                      <p class="host-key-providers"><strong>Managed providers:</strong> AWS Transfer Family exposes the host key under the server's <em>Host key</em> tab in the console. For other providers, run <code>ssh-keyscan</code> against the public hostname.</p>
                    </div>
                  }
                </div>
              }
              <!-- S3 fields -->
              @if (deliveryType === 's3') {
                <div class="delivery-row-two">
                  <mat-form-field appearance="outline" class="delivery-host">
                    <mat-label>Bucket</mat-label>
                    <input matInput formControlName="s3_bucket">
                  </mat-form-field>
                  <mat-form-field appearance="outline" class="delivery-port">
                    <mat-label>Region</mat-label>
                    <input matInput formControlName="s3_region" placeholder="us-east-1">
                  </mat-form-field>
                </div>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Access Key ID</mat-label>
                  <input matInput formControlName="s3_access_key_id" autocomplete="off">
                </mat-form-field>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Secret Access Key</mat-label>
                  <input matInput type="password" formControlName="s3_secret_access_key" autocomplete="new-password">
                  @if (deliveryTargetExists) {
                    <mat-hint>Leave unchanged to keep stored secret</mat-hint>
                  }
                </mat-form-field>
                <mat-form-field appearance="outline" class="full-width">
                  <mat-label>Key Prefix (optional)</mat-label>
                  <input matInput formControlName="s3_prefix" placeholder="deliveries/">
                  <mat-hint>Files placed at prefix/filename.zip inside the bucket</mat-hint>
                </mat-form-field>
              }

              <!-- Bundle filename (SFTP and S3) -->
              <mat-form-field appearance="outline" class="full-width">
                <mat-label>Bundle filename (optional)</mat-label>
                <input matInput formControlName="filename_template" [placeholder]="filenamePlaceholder" autocomplete="off">
                <mat-hint>Fixed text plus tokens. Leave blank for the default: map name and timestamp.</mat-hint>
                @if (form.get('delivery.filename_template')?.errors?.['filenameTemplate']; as msg) {
                  <mat-error>{{ msg }}</mat-error>
                }
              </mat-form-field>
              <div class="token-chips" aria-label="Filename tokens">
                @for (t of filenameTokens; track t.name) {
                  <button type="button" class="token-chip" [title]="t.description" (click)="insertFilenameToken(t.name)">{{ '{' + t.name + '}' }}</button>
                }
              </div>
              @if (filenamePreview) {
                <div class="filename-preview"><span class="filename-preview-label">Example</span> {{ filenamePreview }}</div>
              }
              @if (filenameWarning) {
                <div class="filename-warning"><mat-icon aria-hidden="true">warning_amber</mat-icon>{{ filenameWarning }}</div>
              }
              <mat-checkbox formControlName="named_folder" class="named-folder-option">
                Put the files in a folder named after the bundle
              </mat-checkbox>
              <div class="named-folder-hint">
                Heretto bundles all start with the same <code>ot-output</code> folder, so extracting several into
                one place makes <em>ot-output 2</em>, <em>ot-output 3</em>… With this on, each ZIP holds one folder
                named after it instead, with the files directly inside, so they extract side by side.
              </div>
            </div>
          }
        </div>
    
        <div class="form-footer">
          <button mat-stroked-button type="button" class="btn-cancel" routerLink="/schedules">Cancel</button>
          <button mat-flat-button type="submit" class="btn-save" [disabled]="form.invalid || submitting">
            {{ submitting ? 'Saving…' : (isEdit ? 'Update Schedule' : 'Create Schedule') }}
          </button>
        </div>
      </form>
    </div>
    `,
    changeDetection: ChangeDetectionStrategy.Eager,
    styles: [`
    /* ── Banner ─────────────────────────────────────────────── */
    .page-banner {
      background: linear-gradient(135deg, #011627 0%, #0d2137 100%);
      padding: 0 28px;
      margin: -20px -24px 0;
      color: #fff;
    }
    .banner-breadcrumb {
      font-size: 11px;
      color: rgba(255,255,255,0.5);
      padding-top: 16px;
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .bc-link { color: rgba(255,255,255,0.45); text-decoration: none !important; transition: color 0.1s; }
    .bc-link:hover { color: #79ECDD; }
    .bc-current { color: rgba(255,255,255,0.65); }
    .bc-sep { font-size: 14px; width: 14px; height: 14px; line-height: 14px; color: rgba(255,255,255,0.25); }
    .banner-row {
      display: flex;
      align-items: flex-start;
      padding: 10px 0 18px;
    }
    .banner-left { display: flex; flex-direction: column; gap: 4px; }
    .banner-title { font-size: 22px; font-weight: 700; margin: 0; color: #fff; }
    .banner-subtitle { font-size: 12px; color: rgba(255,255,255,0.5); }

    /* ── Card ───────────────────────────────────────────────── */
    .sn-card {
      background: #fff;
      border: 1px solid #dee2ec;
      border-radius: 4px;
      overflow: hidden;
    }

    /* ── Form sections ───────────────────────────────────────── */
    .form-section-header {
      padding: 8px 20px;
      background: #f8f9fb;
      border-top: 1px solid #dee2ec;
      border-bottom: 1px solid #dee2ec;
    }
    .form-section-header:first-of-type { border-top: none; }
    .form-section-title {
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.8px;
      color: #42526e;
    }
    .form-section-body { padding: 16px 20px 4px; }

    .form-footer {
      display: flex;
      gap: 8px;
      justify-content: flex-end;
      align-items: center;
      padding: 12px 20px;
      border-top: 1px solid #dee2ec;
      background: #f8f9fb;
    }
    .btn-cancel {
      color: #42526e !important;
      border-color: #c5cdd8 !important;
      font-size: 13px !important;
      height: 34px !important;
    }
    .btn-save {
      background: #011627 !important;
      color: #fff !important;
      font-size: 13px !important;
      font-weight: 600 !important;
      height: 34px !important;
    }
    .btn-save[disabled] { opacity: 0.55 !important; }

    /* ── Compact Material form fields ────────────────────────── */
    /* CSS custom properties cascade into Material's internal tokens */
    mat-form-field {
      --mat-form-field-container-height: 42px;
      --mat-form-field-container-vertical-padding: 8px;
      --mat-form-field-container-text-size: 13px;
      --mat-form-field-label-text-size: 13px;
      --mat-form-field-subscript-text-size: 11px;
    }
    /* Fallback: target internal MDC classes directly */
    ::ng-deep .sn-form-card .mat-mdc-form-field-infix {
      min-height: 42px !important;
      padding-top: 8px !important;
      padding-bottom: 8px !important;
    }
    ::ng-deep .sn-form-card input.mat-mdc-input-element,
    ::ng-deep .sn-form-card textarea.mat-mdc-input-element {
      font-size: 13px !important;
    }
    ::ng-deep .sn-form-card .mat-mdc-select-value-text,
    ::ng-deep .sn-form-card .mat-mdc-select-placeholder,
    ::ng-deep .sn-form-card .mat-mdc-select-trigger {
      font-size: 13px !important;
    }

    /* ── Form fields ─────────────────────────────────────────── */
    .full-width { width: 100%; margin-bottom: 8px; }
    .cron-section { margin-bottom: 16px; padding: 0; }
    .cron-label {
      display: block;
      font-size: 11px;
      font-weight: 700;
      color: #42526e;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      margin-bottom: 8px;
    }
    .cron-error { font-size: 12px; margin-top: 4px; }
    .file-picker-param {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .file-picker-param .full-width { flex: 1; }
    .file-picker-param .mat-mdc-form-field-subscript-wrapper {
      display: none;
    }
    .sources-field { display: block; margin-top: 8px; }
    .sources-hint { margin: -4px 0 10px; font-size: 12px; color: #6b778c; }
    .sources-error { font-size: 13px; color: #de350b; }

    /* Hide hop-ui's internal file display — we render our own map cards */
    ::ng-deep .sn-form-card hop-heretto-file-field ul.files { display: none !important; }
    ::ng-deep .sn-form-card hop-heretto-file-field .card:not(.compact) { display: none !important; }

    /* ── Map + release inline rows ───────────────────────────── */
    .map-release-row {
      display: flex;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 8px;
    }
    .map-card {
      flex: 1;
      display: flex;
      align-items: flex-start;
      gap: 10px;
      padding: 8px 10px;
      border: 1px solid #dfe1e6;
      border-radius: 6px;
      background: #fff;
      min-width: 0;
      margin-top: 10px;
    }
    .map-card.map-excluded { border-color: #ffbdad; background: #fff8f6; }
    .map-icon { color: #0065ff; flex-shrink: 0; font-size: 20px; width: 20px; height: 20px; margin-top: 1px; }
    .map-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
    .map-title-row { display: flex; align-items: center; gap: 7px; min-width: 0; }
    .map-title { font-size: 13px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex-shrink: 1; min-width: 0; }
    .map-filename { font-size: 11px; color: #6b778c; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-family: monospace; }
    .map-status-badge {
      flex-shrink: 0;
      padding: 1px 7px;
      border-radius: 9999px;
      font-size: 11px;
      font-weight: 500;
      background: #f4f5f7;
      color: #42526e;
    }
    .map-status-badge.excluded { background: #ffebe6; color: #bf2600; }
    .map-remove {
      flex-shrink: 0;
      width: 28px !important;
      height: 28px !important;
      line-height: 28px !important;
      color: #97a0af !important;
    }
    .map-remove mat-icon { font-size: 16px; width: 16px; height: 16px; }
    .release-select { flex: 0 0 240px; }
    .folder-row {
      display: flex; align-items: center; gap: 10px; padding: 6px 4px 6px 12px; margin-bottom: 6px;
      border: 1px solid #dfe1e6; border-radius: 8px;
    }
    .folder-icon { color: #0065ff; flex-shrink: 0; }
    .folder-info { flex: 1; min-width: 0; display: flex; flex-direction: column; }
    .folder-name { font-weight: 600; font-size: 14px; }
    .folder-path { font-family: monospace; font-size: 12px; color: #6b778c; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .add-folder { margin-top: 2px; }
    .browse-btn {
      height: 42px !important;
      margin-top: 3px;
      font-size: 13px !important;
      color: #42526e !important;
      border-color: #c5cdd8 !important;
    }
    .param-section-label {
      font-size: 11px;
      font-weight: 700;
      color: #42526e;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      margin-bottom: 10px;
      margin-top: 4px;
    }
    .parameter-row { margin-bottom: 8px; }

    /* ── Multi-file param (file_picker) ─────────────────────── */
    .multi-file-param { margin-bottom: 12px; }
    .multi-file-label {
      font-size: 13px;
      color: rgba(0,0,0,0.6);
      margin-bottom: 6px;
    }
    .multi-file-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }
    .file-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 0 4px 0 10px;
      height: 32px;
      border: 1px solid #c5cdd8;
      border-radius: 16px;
      font-size: 13px;
      background: #f4f5f7;
      max-width: 240px;
    }
    .chip-icon { font-size: 14px; width: 14px; height: 14px; color: #6b778c; flex-shrink: 0; }
    .chip-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 0; }
    .chip-remove {
      width: 22px !important;
      height: 22px !important;
      line-height: 22px !important;
      flex-shrink: 0;
      color: #97a0af !important;
      display: flex !important;
      align-items: center !important;
      justify-content: center !important;
    }
    .chip-remove mat-icon { font-size: 14px; width: 14px; height: 14px; line-height: 14px; }
    ::ng-deep .chip-remove .mat-mdc-button-touch-target { display: none; }
    ::ng-deep .chip-remove .mat-icon { display: flex; align-items: center; justify-content: center; }
    .multi-file-hint { font-size: 11px; color: #6b778c; margin-top: 5px; }

    /* ── Delivery section ────────────────────────────────────── */
    .delivery-config { margin-bottom: 8px; }
    .token-chips { display: flex; flex-wrap: wrap; gap: 6px; margin: -4px 0 10px; }
    .token-chip {
      font-family: monospace; font-size: 12px; padding: 3px 9px; cursor: pointer;
      border: 1px solid #dee2ec; border-radius: 12px; background: #f6f7fa; color: #1d1f2b;
    }
    .token-chip:hover { background: #e9edf5; border-color: #b9c2d6; }
    .named-folder-option { display: block; margin: 4px 0 2px; }
    .named-folder-hint { font-size: 12.5px; color: #5e6e82; margin: 0 0 10px 34px; max-width: 640px; }
    .filename-preview { font-size: 12.5px; color: #3d4460; margin-bottom: 8px; }
    .filename-preview-label {
      font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px;
      color: #5e6e82; margin-right: 6px;
    }
    .filename-warning {
      display: flex; align-items: flex-start; gap: 6px; font-size: 12.5px; color: #a65200;
      background: rgba(255,153,0,0.08); border: 1px solid rgba(255,153,0,0.3);
      border-radius: 4px; padding: 6px 10px; margin-bottom: 8px;
    }
    .filename-warning mat-icon { font-size: 16px; width: 16px; height: 16px; flex-shrink: 0; margin-top: 1px; }
    .delivery-row-two {
      display: flex;
      gap: 8px;
      margin-bottom: 0;
    }
    .delivery-host { flex: 3; margin-bottom: 8px; }
    .delivery-port { flex: 1; margin-bottom: 8px; }

    .host-key-help {
      border: 1px solid var(--hop-border, #e0e0e0);
      border-radius: 6px;
      margin-bottom: 16px;
      overflow: hidden;
    }
    .host-key-help-header {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 10px 14px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 500;
      background: var(--hop-surface-subtle, #f5f8ff);
      user-select: none;
    }
    .host-key-help-header:hover { background: var(--hop-surface-hover, #eef2ff); }
    .host-key-help-icon { font-size: 18px; width: 18px; height: 18px; color: #3b6fd4; }
    .host-key-chevron { font-size: 18px; width: 18px; height: 18px; margin-left: auto; opacity: 0.6; }
    .host-key-help-body {
      padding: 12px 16px;
      font-size: 13px;
      line-height: 1.6;
      border-top: 1px solid var(--hop-border, #e0e0e0);
    }
    .host-key-help-body p { margin: 0 0 8px; }
    .host-key-help-body ol { margin: 0 0 8px; padding-left: 20px; }
    .host-key-help-body li { margin-bottom: 6px; }
    .host-key-cmd {
      display: block;
      margin: 6px 0 2px;
      padding: 6px 10px;
      background: var(--hop-code-bg, #1e1e2e);
      color: var(--hop-code-fg, #cdd6f4);
      border-radius: 4px;
      font-family: monospace;
      font-size: 12px;
    }
    .host-key-providers { margin-top: 8px !important; }
    code {
      font-family: monospace;
      font-size: 12px;
      background: var(--hop-code-inline-bg, rgba(0,0,0,0.07));
      padding: 1px 4px;
      border-radius: 3px;
    }
  `]
})
export class ScheduleFormComponent implements OnInit {
  private destroyRef = inject(DestroyRef);

  readonly MASK = '***';

  form: FormGroup;
  isEdit = false;
  scheduleId = '';
  scheduleName = '';
  submitting = false;
  deliveryTargetExists = false;

  readonly filenameTokens = BUNDLE_FILENAME_TOKENS;
  readonly filenamePlaceholder = 'AcmeDocs_{document}';
  private get filenameTemplate(): string { return this.form.get('delivery.filename_template')?.value ?? ''; }
  get filenamePreview(): string { return previewBundleFilename(this.filenameTemplate); }
  get filenameWarning(): string | null { return collisionWarning(this.filenameTemplate); }

  insertFilenameToken(name: string): void {
    const control = this.form.get('delivery.filename_template')!;
    control.setValue(`${control.value ?? ''}{${name}}`);
    control.markAsDirty();
  }
  hostKeyHelpOpen = false;
  deployments: Deployment[] = [];
  scenarios: Scenario[] = [];
  branches: CcmsBranch[] = [];
  scenarioParameters: ScenarioParameter[] = [];
  scenarioParametersReadOnly = false;
  /** Shared single values for non-file params (option, text, boolean). */
  singleParamValues: Record<string, unknown> = {};
  /** Multi-file selections for file_picker / file_uuid_picker params. */
  multiFileParams: Record<string, { id: string; name: string }[]> = {};
  /** Display names for read-only ref-type params. */
  refDisplayValues: Record<string, string> = {};
  /** Saved param sets waiting to be restored once scenario params have loaded. */
  private pendingParamSets: Record<string, unknown>[] | null = null;
  /** The DITA maps chosen in Heretto (published as document_ids). */
  readonly mapsControl = new FormControl<HerettoFile[]>([], { nonNullable: true });
  /** Folders whose direct-child maps are published (folder_ids). */
  folders: HerettoFolder[] = [];
  /** Pinned releases by map ID — for chosen maps, and kept for maps inside folders. */
  documentReleases: Record<string, { id: string; name: string }> = {};
  releasesLoading: Record<string, boolean> = {};
  private releases: Record<string, CcmsRelease[]> = {};
  private mapIds = new Set<string>();
  private hopHeretto = inject(HopHerettoService);
  private api = inject(ApiService);
  /** Each chosen map's Heretto status, and the statuses excluded in Settings. */
  mapStatuses: Record<string, string> = {};
  private excludedStatuses = new Set<string>();
  private readonly exclusions$ = this.api.get<{ value: string }[]>('/settings/status-exclusions').pipe(
    map(rows => new Set(rows.map(r => r.value))),
    catchError(() => of(new Set<string>())),
    shareReplay(1),
  );
  localeOptions: CcmsLocale[] = [];
  localeLoading = false;
  availableStatusValues: string[] = [];
  localeHint = '';

  get selectedScenarioCount(): number {
    return (this.form.get('scenario_ids')?.value as string[] | null)?.length ?? 0;
  }

  get totalLocaleCount(): number {
    const locales = this.form.get('locales')?.value as string[] | null;
    return Math.max(locales?.length ?? 0, 1);
  }

  get fileParamRunCount(): number {
    const counts = this.scenarioParameters
      .filter(p => p.type === 'file_picker' || p.type === 'file_uuid_picker')
      .map(p => (this.multiFileParams[p.name] ?? []).length)
      .filter(n => n > 0);
    return counts.length > 0 ? counts.reduce((a, b) => a * b, 1) : 1;
  }

  get deliveryEnabled(): boolean {
    return !!this.form.get('delivery')?.get('enabled')?.value;
  }

  get deliveryType(): string {
    return this.form.get('delivery')?.get('type')?.value || 'sftp';
  }

  constructor(
    private fb: FormBuilder,
    private scheduleService: ScheduleService,
    private herettoService: HerettoService,
    private notifications: NotificationService,
    private route: ActivatedRoute,
    private router: Router,
    private dialog: MatDialog,
  ) {
    this.form = this.fb.group({
      name: ['', Validators.required],
      description: [''],
      cron_expression: ['', Validators.required],
      scenario_ids: [[], requireNonEmpty],
      deployment_id: [''],
      branch: ['master'],
      locales: [{ value: [], disabled: true }],
      enabled: [true],
      required_status: [null],
      delivery: this.fb.group({
        enabled: [false],
        type: ['sftp'],
        sftp_host: [''],
        sftp_port: [22],
        sftp_username: [''],
        sftp_password: [''],
        sftp_remote_path: ['/'],
        sftp_host_key: [''],
        s3_bucket: [''],
        s3_region: [''],
        s3_access_key_id: [''],
        s3_secret_access_key: [''],
        s3_prefix: [''],
        filename_template: ['', validFilenameTemplate],
        named_folder: [false],
      }),
    });
  }

  ngOnInit() {
    this.herettoService.getDeployments()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({ next: d => this.deployments = d, error: () => {} });

    this.herettoService.getScenarios()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({ next: s => this.scenarios = s, error: () => {} });

    this.herettoService.getBranches()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({ next: b => this.branches = b, error: () => {} });

    this.herettoService.getStatusValues()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({ next: v => this.availableStatusValues = v, error: () => {} });

    this.scheduleId = this.route.snapshot.params['id'];
    if (this.scheduleId) {
      this.isEdit = true;
      this.scheduleService.getById(this.scheduleId)
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe({
          next: (s: Schedule) => {
            this.scheduleName = s.name;
            this.form.patchValue({
              ...s,
              scenario_ids: s.scenario_ids || [],
              locales: s.locales || [],
            });
            this.restoreSources(s);
            const rawParams: unknown[] = (s.publish_parameters as unknown[]) || [];
            // Detect old flat format (list[dict]) vs new format (list[list[dict]]).
            const isNested = rawParams.length > 0 && Array.isArray(rawParams[0]);
            const paramSetsRaw: Record<string, unknown>[][] = isNested
              ? rawParams as Record<string, unknown>[][]
              : (rawParams.length > 0 ? [rawParams as Record<string, unknown>[]] : [[]]);
            // Convert each set from {name, value, ...} list to name→value map.
            this.pendingParamSets = paramSetsRaw.map(set => {
              const overrides: Record<string, unknown> = {};
              for (const p of set) {
                if (p['name'] && p['value'] !== undefined) {
                  overrides[p['name'] as string] = p['value'];
                }
              }
              return overrides;
            });
            if (s.scenario_ids?.length > 0) {
              this.loadScenarioParameters(s.scenario_ids[0]);
            }
          },
        });

      this.scheduleService.getDeliveryTarget(this.scheduleId)
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe({
          next: (target: DeliveryTarget) => {
            this.deliveryTargetExists = true;
            const dg = this.form.get('delivery')!;
            dg.patchValue({
              enabled: target.enabled, type: target.type,
              filename_template: (target.config as { filename_template?: string }).filename_template ?? '',
              named_folder: (target.config as { named_folder?: boolean }).named_folder ?? false,
            });
            if (target.type === 'sftp') {
              const c = target.config as SFTPConfig;
              dg.patchValue({
                sftp_host: c.host, sftp_port: c.port,
                sftp_username: c.username, sftp_password: c.password,
                sftp_remote_path: c.remote_path,
                sftp_host_key: c.host_key,
              });
            } else if (target.type === 's3') {
              const c = target.config as S3Config;
              dg.patchValue({
                s3_bucket: c.bucket, s3_region: c.region,
                s3_access_key_id: c.access_key_id,
                s3_secret_access_key: c.secret_access_key,
                s3_prefix: c.prefix,
              });
            }
          },
          error: () => { /* 404 = no delivery target configured, ignore */ },
        });
    }
  }

  get localeFieldHint(): string {
    if (this.localeLoading) return 'Loading available locales\u2026';
    if (this.localeHint) return this.localeHint;
    return 'Select documents first to see available locales';
  }

  getLanguageName(code: string): string {
    try {
      const dn = new Intl.DisplayNames(['en'], { type: 'language' });
      return dn.of(code.replace('_', '-')) || code;
    } catch {
      return code;
    }
  }

  private fetchLocalesForCurrentDocs(preserveSelection: string[] = []) {
    const docIds = this.parseDocumentIds();
    if (docIds.length === 0) {
      this.localeOptions = [];
      this.localeHint = '';
      this.form.get('locales')?.disable();
      return;
    }
    this.localeLoading = true;
    this.localeHint = '';
    this.form.get('locales')?.disable();
    this.herettoService.getLocalesForDocuments(docIds)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: locales => {
          this.localeLoading = false;
          this.localeOptions = locales;
          // Always enable — "Source" option is always available
          this.form.get('locales')?.enable();
          if (locales.length > 0) {
            this.localeHint = `${locales.length} localised language${locales.length > 1 ? 's' : ''} available`;
          } else {
            this.localeHint = 'No translations found — only "Source" is available';
          }
          // Re-apply saved/previous selection where still valid
          if (preserveSelection.length > 0) {
            const validCodes = new Set(['', ...locales.map(l => l.code)]);
            const kept = preserveSelection.filter(c => validCodes.has(c));
            this.form.get('locales')?.setValue(kept);
          }
        },
        error: () => {
          this.localeLoading = false;
          this.localeOptions = [];
          this.form.get('locales')?.enable();
          this.localeHint = 'Could not load locales';
        },
      });
  }

  onScenarioChange(scenarioIds: string[]) {
    this.singleParamValues = {};
    this.multiFileParams = {};
    this.refDisplayValues = {};
    this.pendingParamSets = null;
    this.scenarioParameters = [];
    this.scenarioParametersReadOnly = false;
    if (scenarioIds.length > 0) {
      this.loadScenarioParameters(scenarioIds[0]);
    }
  }

  private loadScenarioParameters(scenarioId: string) {
    this.herettoService.getScenarioParameters(scenarioId)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: params => {
          this.scenarioParameters = params;
          this.scenarioParametersReadOnly = params.some(p => p['type'] === 'ref');
          // Seed defaults for non-file params where not already set by edit restore.
          for (const p of params) {
            const isFile = p.type === 'file_picker' || p.type === 'file_uuid_picker';
            if (isFile || p.name in this.singleParamValues) continue;
            if (p.type === 'option') {
              this.singleParamValues[p.name] = p.value !== undefined && p.value !== '' ? [String(p.value)] : [];
            } else if (p.value !== undefined && p.value !== '') {
              this.singleParamValues[p.name] = p.value;
            }
          }
          // If edit restore is waiting for param definitions, apply it now.
          if (this.pendingParamSets) {
            this.applyPendingParamSets(params);
            this.pendingParamSets = null;
          }
          this.resolveRefDisplayValues(params);
        },
        error: () => {},
      });
  }

  private applyPendingParamSets(params: ScenarioParameter[]) {
    const filePickerNames = new Set(
      params.filter(p => p.type === 'file_picker' || p.type === 'file_uuid_picker').map(p => p.name)
    );
    const sets: Record<string, unknown>[] = this.pendingParamSets!;
    // Single-value params: take from first set.
    for (const [key, val] of Object.entries(sets[0] ?? {})) {
      if (!filePickerNames.has(key)) this.singleParamValues[key] = val;
    }
    // File-picker params: collect unique values across all sets.
    for (const name of filePickerNames) {
      const seen = new Set<string>();
      const files: { id: string; name: string }[] = [];
      for (const set of sets) {
        const v = set[name] as unknown;
        if (typeof v === 'string' && v && !seen.has(v)) {
          seen.add(v);
          files.push({ id: v, name: v });
        }
      }
      if (files.length > 0) {
        this.multiFileParams[name] = files;
        // Attempt to resolve display names for each file ID.
        for (const f of files) {
          this.herettoService.getDocumentInfo(f.id)
            .pipe(takeUntilDestroyed(this.destroyRef))
            .subscribe({
              next: doc => { f.name = (doc['title'] as string) || (doc['name'] as string) || f.id; },
              error: () => {},
            });
        }
      }
    }
  }

  private resolveRefDisplayValues(params: ScenarioParameter[]) {
    for (const p of params.filter(p => p.type === 'ref' && p.value && typeof p.value === 'string')) {
      const uuid = p.value as string;
      this.herettoService.getDocumentInfo(uuid)
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe({
          next: doc => { this.refDisplayValues[p.name] = `${doc.title || uuid} (${uuid})`; },
          error: () => {},
        });
    }
  }

  getParameterValue(name: string): unknown {
    return this.singleParamValues[name] ?? '';
  }

  getOptionParameterValue(name: string): string[] {
    const val = this.singleParamValues[name];
    if (Array.isArray(val)) return val as string[];
    if (val && typeof val === 'string') return [val];
    return [];
  }

  setParameterValue(name: string, value: unknown) {
    this.singleParamValues[name] = value;
  }

  getMultiFileValues(paramName: string): { id: string; name: string }[] {
    return this.multiFileParams[paramName] ?? [];
  }

  addFileParam(paramName: string) {
    openHerettoFileBrowser(this.dialog, { purpose: `Choose the file for ${paramName}`, credentialsLink: '/credentials' })
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(file => {
        if (!file) return;
        const current = this.multiFileParams[paramName] ?? [];
        if (current.some(f => f.id === file.id)) return;
        this.multiFileParams[paramName] = [...current, { id: file.id, name: file.title || file.name }];
      });
  }

  removeFileParam(paramName: string, index: number) {
    const current = this.multiFileParams[paramName] ?? [];
    this.multiFileParams[paramName] = current.filter((_, i) => i !== index);
  }

  // ── sources: maps, folders and releases ──────────────────────────────

  /** Edit mode: show the saved maps and folders as Heretto files/folders, and name the pinned releases. */
  private restoreSources(s: Schedule) {
    this.documentReleases = Object.fromEntries(
      Object.entries(s.document_releases ?? {}).map(([mapId, releaseId]) => [mapId, { id: releaseId, name: releaseId }]),
    );
    if (!s.document_ids.length && !s.folder_ids?.length) return;
    this.hopHeretto.connections()
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(connections => {
        const conn = connections[0];
        if (!conn) return;
        const placeholder = (id: string): HerettoFile => ({
          id, name: id, title: id, kind: 'map', is_map: true, credential_id: conn.id, credential_name: conn.name,
        });
        this.setMaps(s.document_ids.map(placeholder));
        this.checkStatuses(s.document_ids, false);
        this.fetchLocalesForCurrentDocs(s.locales || []);
        if (s.document_ids.length) {
          forkJoin(s.document_ids.map(id => this.hopHeretto.file(conn.id, id).pipe(catchError(() => of(placeholder(id))))))
            .pipe(takeUntilDestroyed(this.destroyRef))
            .subscribe(files => this.setMaps(files));
        }
        this.folders = (s.folder_ids ?? []).map(id => ({ id, name: id, credential_id: conn.id, credential_name: conn.name }));
        for (const folderId of s.folder_ids ?? []) {
          this.hopHeretto.openFolder(conn.id, folderId)
            .pipe(takeUntilDestroyed(this.destroyRef))
            .subscribe({
              next: listing => this.folders = this.folders.map(f => f.id === folderId ? {
                ...f, name: listing.name, path: listing.path, branch: listing.branch, repository: listing.repository,
              } : f),
              error: () => {},
            });
        }
        for (const mapId of Object.keys(this.documentReleases)) this.loadReleases(mapId);
      });
  }

  private setMaps(files: HerettoFile[]) {
    this.mapsControl.setValue(files, { emitEvent: false });
    this.mapIds = new Set(files.map(f => f.id));
  }

  removeMap(mapId: string) {
    const current = this.mapsControl.value ?? [];
    this.mapsControl.setValue(current.filter(m => m.id !== mapId));
    this.mapsControl.markAsTouched();
    this.onMapsChange();
  }

  /** The user changed the maps: drop pins for removed maps, and reload the locales they share. */
  onMapsChange() {
    const now = new Set(this.mapsControl.value.map(f => f.id));
    for (const id of this.mapIds) {
      if (!now.has(id)) delete this.documentReleases[id];
    }
    const added = [...now].filter(id => !this.mapIds.has(id));
    this.mapIds = now;
    this.form.get('locales')?.setValue([]);
    this.fetchLocalesForCurrentDocs();
    this.checkStatuses(added, true);
  }

  /**
   * Reads the maps' statuses. With `remove`, maps whose status is excluded in Settings
   * are taken back out, saying why — the browser can't grey them out itself.
   */
  private checkStatuses(ids: string[], remove: boolean) {
    if (!ids.length) return;
    const statuses$ = forkJoin(ids.map(id => this.herettoService.getDocumentStatus(id).pipe(
      map(r => [id, r.status ?? ''] as const),
      catchError(() => of([id, ''] as const)),
    )));
    forkJoin({ excluded: this.exclusions$, statuses: statuses$ })
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(({ excluded, statuses }) => {
        this.excludedStatuses = excluded;
        for (const [id, status] of statuses) this.mapStatuses[id] = status;
        if (!remove) return;
        const blocked = this.mapsControl.value.filter(m => ids.includes(m.id) && this.isExcluded(m.id));
        if (!blocked.length) return;
        this.setMaps(this.mapsControl.value.filter(m => !blocked.includes(m)));
        for (const m of blocked) delete this.documentReleases[m.id];
        this.fetchLocalesForCurrentDocs();
        const names = blocked.map(m => `${m.title || m.name} (${this.mapStatuses[m.id]})`).join(', ');
        this.notifications.error(
          `Removed ${names}: ${blocked.length === 1 ? 'its status is' : 'their statuses are'} excluded in Settings.`,
        );
      });
  }

  isExcluded(mapId: string): boolean {
    const status = this.mapStatuses[mapId];
    return !!status && this.excludedStatuses.has(status);
  }

  get hasExcludedMaps(): boolean {
    return this.mapsControl.value.some(m => this.isExcluded(m.id));
  }

  addFolder() {
    openHerettoFolderBrowser(this.dialog, {
      purpose: 'Choose a folder of DITA maps to publish', credentialsLink: '/credentials',
    })
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(folder => {
        if (folder && !this.folders.some(f => f.id === folder.id)) this.folders = [...this.folders, folder];
      });
  }

  removeFolder(id: string) {
    this.folders = this.folders.filter(f => f.id !== id);
  }

  loadReleases(mapId: string) {
    if (this.releases[mapId] || this.releasesLoading[mapId]) return;
    this.releasesLoading[mapId] = true;
    this.herettoService.getReleasesForDocument(mapId)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: releases => {
          this.releases[mapId] = releases;
          this.releasesLoading[mapId] = false;
          const pinned = this.documentReleases[mapId];
          const match = pinned && releases.find(r => r.id === pinned.id);
          if (match) this.documentReleases[mapId] = { id: match.id, name: match.name };
        },
        error: () => {
          this.releases[mapId] = [];
          this.releasesLoading[mapId] = false;
        },
      });
  }

  /** Loaded releases, or the pinned one before they load (so the select can show it). */
  releaseOptions(mapId: string): { id: string; name: string }[] {
    const pinned = this.documentReleases[mapId];
    return this.releases[mapId] ?? (pinned ? [pinned] : []);
  }

  noReleases(mapId: string): boolean {
    return !this.releasesLoading[mapId] && this.releases[mapId]?.length === 0;
  }

  setRelease(mapId: string, releaseId: string) {
    if (!releaseId) {
      delete this.documentReleases[mapId];
      return;
    }
    const release = this.releaseOptions(mapId).find(r => r.id === releaseId);
    if (release) this.documentReleases[mapId] = { id: release.id, name: release.name };
  }

  onSubmit() {
    if (this.form.invalid || this.submitting) return;
    if (this.hasExcludedMaps) {
      this.notifications.error('Remove the maps with a status excluded in Settings before saving.');
      return;
    }
    this.submitting = true;

    const value = this.form.getRawValue();

    // Build list[list[dict]] from the cartesian product of multi-file param values.
    // Non-file params are shared across every generated set.
    // Only include file-picker params that have at least one file selected (dense indexing).
    const includedPickerParams = this.scenarioParameters.filter(
      p => (p.type === 'file_picker' || p.type === 'file_uuid_picker') &&
           (this.multiFileParams[p.name] ?? []).length > 0
    );
    const fileArrays = includedPickerParams.map(p => this.multiFileParams[p.name]!);
    // Cartesian product: [[f1,f2]] × [[g1,g2]] → [[f1,g1],[f1,g2],[f2,g1],[f2,g2]]
    const combos: { id: string; name: string }[][] = fileArrays.length > 0
      ? fileArrays.reduce<{ id: string; name: string }[][]>(
          (acc, arr) => acc.flatMap(combo => arr.map(f => [...combo, f])),
          [[]]
        )
      : [[]];
    const buildSet = (fileValues: { id: string; name: string }[]) => {
      const set: Record<string, unknown>[] = [];
      for (const p of this.scenarioParameters) {
        const { options: _opts, ...rest } = p as Record<string, unknown>;
        const isFile = p.type === 'file_picker' || p.type === 'file_uuid_picker';
        if (isFile) {
          const idx = includedPickerParams.indexOf(p);
          if (idx >= 0 && fileValues[idx]) set.push({ ...rest, value: fileValues[idx].id });
        } else if (p.name in this.singleParamValues) {
          set.push({ ...rest, value: this.singleParamValues[p.name] });
        }
      }
      return set;
    };
    const publishParameters = combos.map(buildSet);

    const input = {
      name: value.name,
      description: value.description,
      cron_expression: value.cron_expression,
      scenario_ids: value.scenario_ids || [],
      deployment_id: value.deployment_id,
      document_ids: this.parseDocumentIds(),
      folder_ids: this.folders.map(f => f.id),
      document_releases: Object.fromEntries(
        Object.entries(this.documentReleases).map(([k, v]) => [k, v.id])
      ),
      branch: value.branch,
      locales: value.locales || [],
      publish_parameters: publishParameters,
      enabled: value.enabled,
      required_status: value.required_status || null,
    };

    const obs = this.isEdit
      ? this.scheduleService.update(this.scheduleId, input)
      : this.scheduleService.create(input);

    obs.pipe(takeUntilDestroyed(this.destroyRef)).subscribe({
      next: (schedule) => {
        this.saveDeliveryTarget(schedule.id, () => {
          this.notifications.success(`Schedule ${this.isEdit ? 'updated' : 'created'}`);
          this.router.navigate(['/schedules', schedule.id]);
        });
      },
      error: (err: unknown) => { console.error('Schedule save error:', err); this.submitting = false; },
    });
  }

  private saveDeliveryTarget(scheduleId: string, onComplete: () => void): void {
    const dv = this.form.get('delivery')!.value;

    if (!dv.enabled) {
      if (this.deliveryTargetExists) {
        this.scheduleService.deleteDeliveryTarget(scheduleId)
          .pipe(takeUntilDestroyed(this.destroyRef))
          .subscribe({ next: onComplete, error: () => onComplete() });
      } else {
        onComplete();
      }
      return;
    }

    const body = dv.type === 'sftp'
      ? {
          type: 'sftp' as const,
          host: dv.sftp_host,
          port: dv.sftp_port || 22,
          username: dv.sftp_username,
          password: dv.sftp_password,
          remote_path: dv.sftp_remote_path || '/',
          host_key: dv.sftp_host_key,
          filename_template: (dv.filename_template ?? '').trim(),
          named_folder: !!dv.named_folder,
          enabled: true,
        }
      : {
          type: 's3' as const,
          bucket: dv.s3_bucket,
          region: dv.s3_region,
          access_key_id: dv.s3_access_key_id,
          secret_access_key: dv.s3_secret_access_key,
          prefix: dv.s3_prefix || '',
          filename_template: (dv.filename_template ?? '').trim(),
          named_folder: !!dv.named_folder,
          enabled: true,
        };

    this.scheduleService.upsertDeliveryTarget(scheduleId, body)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe({
        next: () => onComplete(),
        error: (err: unknown) => {
          console.error('Delivery target save failed:', err);
          this.notifications.success(`Schedule saved — delivery target could not be configured`);
          onComplete();
        },
      });
  }

  private parseDocumentIds(): string[] {
    return this.mapsControl.value.map(f => f.id);
  }
}
