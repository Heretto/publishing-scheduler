import { TestBed } from '@angular/core/testing';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideHttpClient } from '@angular/common/http';
import { PermissionsService } from './permissions.service';

describe('PermissionsService', () => {
  let http: HttpTestingController;

  function create(): PermissionsService {
    TestBed.configureTestingModule({ providers: [provideHttpClient(), provideHttpClientTesting()] });
    http = TestBed.inject(HttpTestingController);
    return TestBed.inject(PermissionsService);
  }

  afterEach(() => http.verify());

  it('cannot edit until the server says it can', () => {
    const service = create();
    expect(service.canEdit()).toBeFalse();
    http.expectOne('/api/v1/settings/permissions').flush({ can_edit: true });
    expect(service.canEdit()).toBeTrue();
  });

  it('stays read-only when the server says so', () => {
    const service = create();
    http.expectOne('/api/v1/settings/permissions').flush({ can_edit: false });
    expect(service.canEdit()).toBeFalse();
  });

  it('stays read-only if the request fails', () => {
    const service = create();
    http.expectOne('/api/v1/settings/permissions').flush('nope', { status: 500, statusText: 'Server Error' });
    expect(service.canEdit()).toBeFalse();
  });

  it('refresh asks again and updates the answer', () => {
    const service = create();
    http.expectOne('/api/v1/settings/permissions').flush({ can_edit: true });
    let result: boolean | undefined;
    service.refresh().subscribe(v => (result = v));
    http.expectOne('/api/v1/settings/permissions').flush({ can_edit: false });
    expect(result).toBeFalse();
    expect(service.canEdit()).toBeFalse();
  });
});
