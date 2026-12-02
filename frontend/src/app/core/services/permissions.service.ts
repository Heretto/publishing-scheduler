import { Injectable, inject, signal } from '@angular/core';
import { Observable, of } from 'rxjs';
import { catchError, map, tap } from 'rxjs/operators';
import { ApiService } from './api.service';

/**
 * What the signed-in user may do. The server decides and enforces it on every request; this
 * only lets the UI leave out controls that would be refused, instead of offering a button
 * that ends in an error.
 */
@Injectable({ providedIn: 'root' })
export class PermissionsService {
  private api = inject(ApiService);

  /** Whether the user may change schedules, delivery targets and exclusions, and run schedules. */
  readonly canEdit = signal(false);

  constructor() {
    this.refresh().subscribe();
  }

  /** Ask the server again (after sign-in, and before showing an editing page). */
  refresh(): Observable<boolean> {
    return this.api.get<{ can_edit: boolean }>('/settings/permissions').pipe(
      map(response => !!response.can_edit),
      catchError(() => of(false)),
      tap(allowed => this.canEdit.set(allowed)),
    );
  }
}
