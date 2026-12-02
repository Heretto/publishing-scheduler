import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';
import { map } from 'rxjs/operators';
import { PermissionsService } from '../services/permissions.service';

/** Editing pages are for users who may change schedules; anyone else goes back to the dashboard. */
export const editGuard: CanActivateFn = () => {
  const router = inject(Router);
  return inject(PermissionsService).refresh().pipe(
    map(allowed => {
      if (allowed) return true;
      router.navigate(['/dashboard']);
      return false;
    }),
  );
};
